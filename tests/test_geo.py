"""Tests for haversine math, avoid zones, geocode cache, and drive routing."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from selkie.db import get_connection, init_db, save_cached_geocode
from selkie.models import AvoidZone
from selkie.services.geo import (
    check_avoid_zones,
    compute_drive_minutes,
    fetch_drive_isochrones,
    geocode_address,
    haversine_miles,
)


def test_haversine_miles_accuracy() -> None:
    assert haversine_miles(43.6591, -70.2568, 43.6591, -70.2568) == pytest.approx(0.0)

    portland_to_boston = haversine_miles(43.6591, -70.2568, 42.3601, -71.0589)
    assert 96.0 <= portland_to_boston <= 101.0


def test_avoid_zone_hit_and_miss() -> None:
    zones = [
        AvoidZone(name="Downtown Core", lat=43.6591, lng=-70.2568, radius_miles=1.5),
        AvoidZone(name="Industrial Park", lat=43.6800, lng=-70.3100, radius_miles=1.0),
    ]

    assert check_avoid_zones(43.6600, -70.2575, zones) == "Downtown Core"
    assert check_avoid_zones(43.6810, -70.3095, zones) == "Industrial Park"
    assert check_avoid_zones(43.8000, -70.1000, zones) is None


def test_geocode_cache_hit_and_nominatim_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        save_cached_geocode(conn, "100 Congress St, Portland, ME", 43.6602, -70.2504, "100 Congress St")

        def fail_if_called(request: httpx.Request) -> httpx.Response:
            raise AssertionError("Network should not be called on geocode cache hit")

        no_net_client = httpx.Client(transport=httpx.MockTransport(fail_if_called))
        cached = geocode_address(conn, "  100 congress st, portland, me ", http_client=no_net_client)
        assert cached == (pytest.approx(43.6602), pytest.approx(-70.2504), "100 Congress St")

        seen_headers: list[str] = []

        def mock_nominatim(request: httpx.Request) -> httpx.Response:
            seen_headers.append(request.headers.get("user-agent", ""))
            return httpx.Response(
                200,
                json=[{"lat": "43.6522", "lon": "-70.2544", "display_name": "Portland Public Library"}],
            )

        net_client = httpx.Client(transport=httpx.MockTransport(mock_nominatim))
        resolved = geocode_address(conn, "5 Monument Sq, Portland, ME", http_client=net_client)
        assert resolved == (pytest.approx(43.6522), pytest.approx(-70.2544), "Portland Public Library")
        assert seen_headers == ["SelkieJobApp/0.1"]

        cached_second = geocode_address(conn, "5 Monument Sq, Portland, ME", http_client=no_net_client)
        assert cached_second == resolved
    finally:
        conn.close()


def test_drive_minutes_osrm_and_fallback_and_isochrones() -> None:
    def osrm_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=json.dumps({"routes": [{"duration": 1500.0}]}))

    osrm_client = httpx.Client(transport=httpx.MockTransport(osrm_ok))
    minutes = compute_drive_minutes(43.6591, -70.2568, 43.7800, -70.1800, http_client=osrm_client)
    assert minutes == pytest.approx(25.0)

    def osrm_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    failing_client = httpx.Client(transport=httpx.MockTransport(osrm_down))
    fallback = compute_drive_minutes(43.6591, -70.2568, 43.7800, -70.1800, http_client=failing_client)
    expected = round(haversine_miles(43.6591, -70.2568, 43.7800, -70.1800) * 1.25 / 35.0 * 60.0, 2)
    assert fallback == pytest.approx(expected)

    assert fetch_drive_isochrones(43.6591, -70.2568, 15, 60, ors_api_key="") is None
