"""Job board scraping, normalization, geo/filter evaluation, and SQLite ingestion."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import math
import re
import sqlite3
import threading
from typing import Any
from urllib.parse import urlparse

import jobspy

from selkie.config import Settings
from selkie.db import get_cached_geocode, get_master_profile, is_known_posting, upsert_job
from selkie.models import AvoidZone, JobRecord, JobStatus, UserPreferences
from selkie.services.filters import evaluate_job_against_preferences
from selkie.services.geo import compute_drive_minutes, geocode_address

_DEFAULT_SITES = ["indeed", "glassdoor"]

_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
_COUNTY_RE = re.compile(r"\bcounty$", re.IGNORECASE)


def _extract_city_state(text: str) -> str | None:
    """Extract 'City, State' from a full street address or Nominatim display_name."""
    raw_parts = [p.strip() for p in text.split(",") if p.strip()]
    filtered = [
        p
        for p in raw_parts
        if p.lower() not in {"united states", "united states of america", "usa", "us"}
        and not _ZIP_RE.match(p)
        and not _COUNTY_RE.search(p)
    ]
    if len(filtered) >= 2:
        return f"{filtered[-2]}, {filtered[-1]}"
    return None


def _resolve_board_location(conn: sqlite3.Connection, prefs: UserPreferences) -> str | None:
    """Resolve a job-board-friendly 'City, State' string from user preferences."""
    raw = (prefs.home_address or "").strip()
    if not raw:
        return None
    extracted = _extract_city_state(raw)
    if extracted:
        return extracted
    cached = get_cached_geocode(conn, raw)
    if cached is not None and cached[2]:
        from_cache = _extract_city_state(cached[2])
        if from_cache:
            return from_cache
    geocoded = geocode_address(conn, raw)
    if geocoded is not None and geocoded[2]:
        from_geo = _extract_city_state(geocoded[2])
        if from_geo:
            return from_geo
    return raw

_HOURS_RANGE_RE = re.compile(
    r"\b(\d{1,2}(?:\.\d+)?)\s*(?:-|to|–)\s*(\d{1,2}(?:\.\d+)?)\+?\s*(?:hours?|hrs?)\b(\s*(?:(?:per|/|a|each|every)\s*(?:week|wk)|weekly)\b)?",
    re.IGNORECASE,
)
_HOURS_SINGLE_RE = re.compile(
    r"\b(\d{1,2}(?:\.\d+)?)\+?\s*(?:hours?|hrs?)\s*(?:(?:per|/|a|each|every)\s*(?:week|wk)|weekly)\b",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(r"\bbetween\s+(\d{1,2}(?:\.\d+)?)\s+and\s+(?=\d)", re.IGNORECASE)
_NOT_WEEKLY_RE = re.compile(
    r"(?:[\s-]*(?:long[\s-]+)?shifts?"
    r"|\s*(?:per|/|a|an|each|every)\s*(?:day|shift|month|year|pay period)"
    r"|\s*of\s+(?:paid\s+)?(?:sick|vacation|pto|leave|time off|training))\b",
    re.IGNORECASE,
)


def _clean_value(value: Any) -> Any:
    """Convert pandas/numpy NaN values to None."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() == "nan":
            return None
        return stripped
    return value


def _to_float(value: Any) -> float | None:
    """Convert a scalar value to float when valid and positive/non-NaN."""
    cleaned = _clean_value(value)
    if cleaned is None:
        return None
    try:
        num = float(cleaned)
    except (TypeError, ValueError):
        return None
    if math.isnan(num):
        return None
    return num


def _format_location(value: Any) -> str | None:
    """Normalize a string or mapping location field into a single address string."""
    cleaned = _clean_value(value)
    if cleaned is None:
        return None
    if isinstance(cleaned, dict):
        parts = [
            str(cleaned[k]).strip()
            for k in ("city", "state", "country")
            if _clean_value(cleaned.get(k)) is not None
        ]
        return ", ".join(parts) if parts else None
    return str(cleaned)


def _format_job_type(value: Any) -> str | None:
    """Normalize a job_type string, enum, or list into a clean string."""
    cleaned = _clean_value(value)
    if cleaned is None:
        return None
    if isinstance(cleaned, (list, tuple, set)):
        items = [str(item).strip() for item in cleaned if _clean_value(item) is not None]
        return ", ".join(items) if items else None
    return str(cleaned)


def _extract_domain(url_value: Any) -> str | None:
    """Extract a clean domain name from a company URL."""
    cleaned = _clean_value(url_value)
    if not cleaned:
        return None
    parsed = urlparse(str(cleaned))
    host = parsed.netloc.strip().lower()
    if not host:
        return None
    return host.removeprefix("www.")


def normalize_hourly_pay(
    min_amount: float | None,
    max_amount: float | None,
    interval: str | None,
) -> tuple[float | None, float | None]:
    """Convert raw salary amounts to hourly rates based on pay interval."""
    lo = _to_float(min_amount)
    hi = _to_float(max_amount)
    if lo is None and hi is None:
        return (None, None)

    divisor_map = {
        "hourly": 1.0,
        "hour": 1.0,
        "daily": 8.0,
        "day": 8.0,
        "weekly": 40.0,
        "week": 40.0,
        "monthly": 40.0 * 4.3333,
        "month": 40.0 * 4.3333,
        "yearly": 2080.0,
        "year": 2080.0,
        "annual": 2080.0,
        "annually": 2080.0,
    }
    key = (str(interval).strip().lower() if _clean_value(interval) else "hourly")
    divisor = divisor_map.get(key, 1.0)

    norm_lo = round(lo / divisor, 2) if lo is not None else None
    norm_hi = round(hi / divisor, 2) if hi is not None else None
    return (norm_lo, norm_hi)


def parse_hours_from_description(description: str | None) -> tuple[float | None, float | None]:
    """Extract weekly hours range or single value from a job description."""
    if not description:
        return (None, None)

    description = _BETWEEN_RE.sub(r"\1 to ", description)
    ranges = [
        match
        for match in _HOURS_RANGE_RE.finditer(description)
        if 1.0 <= float(match.group(1)) <= float(match.group(2)) <= 80.0
    ]
    weekly = next((match for match in ranges if match.group(3)), None)
    if weekly:
        return (float(weekly.group(1)), float(weekly.group(2)))

    single_match = _HOURS_SINGLE_RE.search(description)
    if single_match:
        hrs = float(single_match.group(1))
        if 1.0 <= hrs <= 80.0:
            return (hrs, hrs)

    for match in ranges:
        if not _NOT_WEEKLY_RE.match(description, match.end()):
            return (float(match.group(1)), float(match.group(2)))

    return (None, None)


def _build_external_id(row: dict[str, Any], source_board: str | None, title: str, company: str | None, url: str | None) -> str:
    """Create a deterministic external_id from board ID or posting attributes."""
    raw_id = _clean_value(row.get("id"))
    board = source_board or "unknown"
    if raw_id is not None:
        return f"{board}:{raw_id}"
    digest = hashlib.sha256(
        f"{board}|{title}|{company or ''}|{url or ''}".encode("utf-8")
    ).hexdigest()[:16]
    return f"{board}:{digest}"


class ScrapeCounts(dict[str, int]):
    """Totals from one scrape round, plus the ids of every posting the boards returned."""

    def __init__(self, counts: dict[str, int], external_ids: set[str]) -> None:
        super().__init__(counts)
        self.external_ids = external_ids


def scrape_and_ingest(
    conn: sqlite3.Connection,
    prefs: UserPreferences,
    avoid_zones: list[AvoidZone],
    settings: Settings,
    results_wanted: int = 25,
    sites: list[str] | None = None,
    offset: int = 0,
    stop_event: threading.Event | None = None,
    on_job_accepted: Callable[[int], None] | None = None,
) -> ScrapeCounts:
    """Scrape configured job boards, filter against preferences, and upsert accepted jobs."""
    search_terms = [t.strip() for t in prefs.search_terms if t.strip()] or ["part time"]
    target_sites = sites if sites is not None else _DEFAULT_SITES
    raw_home = prefs.home_address.strip() or None

    home_lat = prefs.home_lat
    home_lng = prefs.home_lng
    if (home_lat is None or home_lng is None) and raw_home:
        geocoded_home = geocode_address(conn, raw_home)
        if geocoded_home is not None:
            home_lat, home_lng, _ = geocoded_home

    location_query = _resolve_board_location(conn, prefs)

    counts = {
        "scraped": 0,
        "accepted": 0,
        "filtered_out": 0,
        "duplicates": 0,
    }
    seen_external_ids: set[str] = set()
    ors_key = (settings.ors_api_key or "").strip()
    profile = get_master_profile(conn)
    board_answered = False
    board_error: Exception | None = None

    for term in search_terms:
        if stop_event is not None and stop_event.is_set():
            break
        records: list[dict[str, Any]] = []
        for site in target_sites:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                df = jobspy.scrape_jobs(
                    site_name=[site],
                    search_term=term,
                    location=location_query,
                    results_wanted=results_wanted,
                    offset=offset,
                    description_format="markdown",
                    fetch_description=True,
                )
            except Exception as exc:
                board_error = exc
                continue
            board_answered = True
            if df is None or df.empty:
                continue
            for rec in df.to_dict(orient="records"):
                rec.setdefault("site", site)
                records.append(rec)

        for row in records:
            if stop_event is not None and stop_event.is_set():
                break
            counts["scraped"] += 1

            title = str(_clean_value(row.get("title")) or "Untitled Role")
            source_board = _clean_value(row.get("site"))
            source_board_str = str(source_board) if source_board is not None else None
            company = _clean_value(row.get("company"))
            company_str = str(company) if company is not None else None
            url = _clean_value(row.get("job_url")) or _clean_value(row.get("job_url_direct"))
            url_str = str(url) if url is not None else None

            external_id = _build_external_id(row, source_board_str, title, company_str, url_str)
            if external_id in seen_external_ids:
                counts["duplicates"] += 1
                continue
            seen_external_ids.add(external_id)
            if is_known_posting(conn, external_id, url_str):
                counts["duplicates"] += 1
                continue

            description = _clean_value(row.get("description"))
            description_str = str(description) if description is not None else None
            location_raw = _format_location(row.get("location"))
            employment_type = _format_job_type(row.get("job_type"))
            company_domain = _extract_domain(row.get("company_url_direct") or row.get("company_url"))

            hourly_min, hourly_max = normalize_hourly_pay(
                row.get("min_amount"),
                row.get("max_amount"),
                _clean_value(row.get("interval")),
            )
            hours_min, hours_max = parse_hours_from_description(description_str)

            lat: float | None = None
            lng: float | None = None
            approx_location = False
            if location_raw:
                geocoded = geocode_address(conn, location_raw)
                if geocoded is not None:
                    lat, lng, _ = geocoded
                else:
                    approx_location = True
            else:
                approx_location = True

            drive_minutes: float | None = None
            if (
                home_lat is not None
                and home_lng is not None
                and lat is not None
                and lng is not None
            ):
                drive_minutes = compute_drive_minutes(
                    home_lat,
                    home_lng,
                    lat,
                    lng,
                    ors_api_key=ors_key,
                )

            candidate = JobRecord(
                external_id=external_id,
                source_board=source_board_str,
                title=title,
                company=company_str,
                company_domain=company_domain,
                url=url_str,
                location_raw=location_raw,
                lat=lat,
                lng=lng,
                approx_location=approx_location,
                employment_type=employment_type,
                hourly_min=hourly_min,
                hourly_max=hourly_max,
                hours_per_week_min=hours_min,
                hours_per_week_max=hours_max,
                drive_minutes=drive_minutes,
                description=description_str,
                status=JobStatus.QUEUED,
            )

            filter_result = evaluate_job_against_preferences(
                candidate, prefs, avoid_zones, profile=profile
            )
            if not filter_result.accepted:
                counts["filtered_out"] += 1
                continue

            candidate.missing_pay = filter_result.missing_pay
            candidate.missing_hours = filter_result.missing_hours
            candidate.weekly_gross_min = filter_result.weekly_gross_min
            candidate.weekly_gross_max = filter_result.weekly_gross_max
            candidate.monthly_net_min = filter_result.monthly_net_min
            candidate.monthly_net_max = filter_result.monthly_net_max
            candidate.avoid_zone_hit = filter_result.avoid_zone_hit

            saved = upsert_job(conn, candidate)
            counts["accepted"] += 1
            if on_job_accepted is not None and saved.id is not None:
                on_job_accepted(saved.id)

    if board_error is not None and not board_answered:
        raise RuntimeError(f"Every job board returned an error: {board_error}")
    return ScrapeCounts(counts, seen_external_ids)
