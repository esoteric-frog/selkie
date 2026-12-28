from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.db import get_connection, get_job, get_user_preferences, list_avoid_zones, upsert_job
from selkie.main import create_app
from selkie.models import JobRecord
from selkie.services.geo import geocode_address

PAGES = ["/", "/review", "/rank", "/submit", "/settings", "/welcome"]


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for module in ("onboarding", "settings"):
        monkeypatch.setattr(f"selkie.routes.{module}.geocode_address", lambda conn, address: None)
    settings = Settings(
        _env_file=None, db_path=tmp_path / "selkie.db", data_dir=tmp_path / "data",
        llm_provider="none",
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        db = get_connection(settings.db_path)
        yield client, db
        db.close()


def test_clearing_samples_with_no_address_shows_the_result(app) -> None:
    client, _ = app
    client.post("/jobs/seed-sample")
    page = client.post("/jobs/clear-samples").text
    assert "Removed 5 sample job(s)." in page


@pytest.mark.parametrize(
    "url,data",
    [
        ("/welcome", {"home_address": "a" * 100_000}),
        ("/settings/preferences", {"home_address": "a" * 100_000}),
        ("/settings/avoid-zones", {"name": "Gym", "address": "a" * 100_000}),
    ],
)
def test_very_long_address_is_refused(app, url: str, data: dict[str, str]) -> None:
    client, db = app
    resp = client.post(url, data=data)
    assert resp.status_code == 200
    assert "address is too long" in resp.text
    assert get_user_preferences(db).home_address == ""


def test_very_long_address_is_not_sent_to_the_map_service(app) -> None:
    assert geocode_address(app[1], "a" * 100_000) is None


@pytest.mark.parametrize(
    "url,data",
    [
        ("/settings/avoid-zones", {"name": "n" * 80_000, "lat": "30", "lng": "-97"}),
        ("/settings/blocked-titles/remove", {"word": "w" * 80_000}),
    ],
)
def test_very_long_name_gives_a_short_web_address(app, url: str, data: dict[str, str]) -> None:
    resp = app[0].post(url, data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert len(resp.headers["location"]) < 4000


@pytest.mark.parametrize("field,value", [("lat", "999"), ("lng", "999"), ("lat", "inf"), ("lng", "nan"), ("lat", "abc")])
def test_places_that_do_not_exist_are_refused(app, field: str, value: str) -> None:
    client, db = app
    home = {"home_lat": "30", "home_lng": "-97", f"home_{field}": value}
    page = client.post("/settings/preferences", data=home)
    assert page.status_code == 200 and "Not saved" in page.text
    assert get_user_preferences(db).home_lat is None
    zone = {"name": "Gym", "lat": "30", "lng": "-97", field: value}
    assert client.post("/settings/avoid-zones", data=zone).status_code == 200
    assert list_avoid_zones(db) == []


@pytest.mark.parametrize("field", ["home_lat", "home_lng"])
def test_coordinate_boxes_have_limits(app, field: str) -> None:
    page = app[0].get("/settings").text
    limit = 90 if field.endswith("lat") else 180
    assert f'min="-{limit}" max="{limit}"' in page.split(f'name="{field}"')[1].split(">")[0]


@pytest.mark.parametrize("value", ["inf", "nan", "1e308"])
@pytest.mark.parametrize(
    "url,field",
    [("/settings/preferences", f) for f in (
        "weight_enjoyability", "weight_networking", "rank_pay_weight", "rank_enjoy_weight",
        "min_hourly_pay", "min_hours_per_week", "effective_tax_rate",
    )]
    + [("/welcome", "min_hourly_pay"), ("/welcome", "full_time_min_hourly_pay")]
    + [("/settings/avoid-zones", "radius_miles")],
)
def test_bad_numbers_are_refused_and_pages_still_work(app, url: str, field: str, value: str) -> None:
    client, db = app
    before = get_user_preferences(db)
    data = {"home_address": "Austin, TX", "name": "Gym", "lat": "30", "lng": "-97", field: value}
    assert client.post(url, data=data).status_code < 500
    assert get_user_preferences(db) == before
    assert list_avoid_zones(db) == []
    for page in PAGES:
        assert client.get(page).status_code == 200, page


@pytest.mark.parametrize("value", ["inf", "nan", "1e308"])
def test_bad_job_numbers_are_not_saved(app, value: str) -> None:
    client, db = app
    job = upsert_job(db, JobRecord(title="Clerk", url="https://example.com/j"))
    client.post(f"/jobs/{job.id}/approve", data={"hourly_estimate": value, "drive_minutes_estimate": value})
    client.post(f"/rank/{job.id}/enjoyability", data={"enjoyability": value})
    scores = {k: value for k in ("take_home_pay", "enjoyability", "travel_distance", "privacy_odds", "networking")}
    assert client.post(f"/jobs/{job.id}/scores", data=scores | {"phase": "pre"}).status_code < 500
    saved = get_job(db, job.id)
    assert (saved.hourly_min, saved.drive_minutes, saved.user_enjoyability) == (None, None, None)
    for page in [*PAGES, f"/jobs/{job.id}"]:
        assert client.get(page).status_code == 200, page
