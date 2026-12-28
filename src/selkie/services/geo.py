"""Geocoding, drive-time routing, isochrones, and avoid-zone checks."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

import httpx
import openrouteservice

from selkie.db import get_cached_geocode, save_cached_geocode
from selkie.models import AvoidZone

MAX_ADDRESS_LENGTH = 300
_EARTH_RADIUS_MILES = 3958.7613
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_NOMINATIM_USER_AGENT = "SelkieJobApp/0.1"
_OSRM_BASE_URL = "https://router.project-osrm.org/route/v1/driving"


def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in miles between two WGS84 coordinates."""
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)

    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(dlng / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return _EARTH_RADIUS_MILES * c


def geocode_address(
    conn: sqlite3.Connection,
    address: str,
    http_client: httpx.Client | None = None,
) -> tuple[float, float, str] | None:
    """Resolve an address to (lat, lng, display_name), caching results in SQLite."""
    query = address.strip()
    if not query or len(query) > MAX_ADDRESS_LENGTH:
        return None

    cached = get_cached_geocode(conn, query)
    if cached is not None:
        return cached

    try:
        if http_client is not None:
            resp = http_client.get(
                _NOMINATIM_URL,
                params={"q": query, "format": "json", "limit": 1},
                headers={"User-Agent": _NOMINATIM_USER_AGENT},
            )
        else:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(
                    _NOMINATIM_URL,
                    params={"q": query, "format": "json", "limit": 1},
                    headers={"User-Agent": _NOMINATIM_USER_AGENT},
                )
        resp.raise_for_status()
        results = resp.json()
    except (httpx.HTTPError, ValueError):
        return None

    if not isinstance(results, list) or not results:
        return None

    first = results[0]
    try:
        lat = float(first["lat"])
        lng = float(first["lon"])
    except (KeyError, TypeError, ValueError):
        return None

    display_name = str(first.get("display_name") or query)
    save_cached_geocode(conn, query, lat, lng, display_name)
    return (lat, lng, display_name)


def compute_drive_minutes(
    home_lat: float,
    home_lng: float,
    dest_lat: float,
    dest_lng: float,
    ors_api_key: str = "",
    http_client: httpx.Client | None = None,
) -> float:
    """Estimate driving duration in minutes via ORS, OSRM, or road-speed fallback."""
    key = (ors_api_key or "").strip()
    if key:
        try:
            ors_client = openrouteservice.Client(key=key)
            directions = ors_client.directions(
                coordinates=[(home_lng, home_lat), (dest_lng, dest_lat)],
                profile="driving-car",
            )
            routes = directions.get("routes", [])
            if routes:
                duration_sec = float(routes[0]["summary"]["duration"])
                return round(duration_sec / 60.0, 2)
        except Exception:
            pass

    osrm_url = (
        f"{_OSRM_BASE_URL}/{home_lng},{home_lat};{dest_lng},{dest_lat}"
    )
    try:
        if http_client is not None:
            resp = http_client.get(osrm_url, params={"overview": "false"})
        else:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(osrm_url, params={"overview": "false"})
        resp.raise_for_status()
        data = resp.json()
        routes = data.get("routes", [])
        if routes:
            duration_sec = float(routes[0]["duration"])
            return round(duration_sec / 60.0, 2)
    except Exception:
        pass

    miles = haversine_miles(home_lat, home_lng, dest_lat, dest_lng)
    return round(miles * 1.25 / 35.0 * 60.0, 2)


def fetch_drive_isochrones(
    home_lat: float,
    home_lng: float,
    min_minutes: int,
    max_minutes: int,
    ors_api_key: str = "",
) -> dict[str, Any] | None:
    """Fetch ORS driving isochrone GeoJSON FeatureCollection when an API key is configured."""
    key = (ors_api_key or "").strip()
    if not key:
        return None
    try:
        ors_client = openrouteservice.Client(key=key)
        ranges = sorted({max(1, min_minutes) * 60, max(1, max_minutes) * 60})
        result = ors_client.isochrones(
            locations=[[home_lng, home_lat]],
            profile="driving-car",
            range=ranges,
        )
        if isinstance(result, dict):
            return result
    except Exception:
        return None
    return None


def check_avoid_zones(
    lat: float,
    lng: float,
    avoid_zones: list[AvoidZone],
) -> str | None:
    """Return the name of the first avoid zone containing (lat, lng), or None."""
    for zone in avoid_zones:
        if haversine_miles(lat, lng, zone.lat, zone.lng) <= zone.radius_miles:
            return zone.name
    return None
