from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.db import get_connection, get_master_profile, get_user_preferences, list_avoid_zones
from selkie.main import create_app
from selkie.models import JobRecord
from selkie.services.filters import evaluate_job_against_preferences

_KNOWN = {"austin, tx": (30.27, -97.74, "Austin"), "dallas, tx": (32.78, -96.8, "Dallas")}


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def geocode(conn, address):
        return _KNOWN.get(address.strip().lower())

    monkeypatch.setattr("selkie.routes.onboarding.geocode_address", geocode)
    monkeypatch.setattr("selkie.routes.settings.geocode_address", geocode)
    settings = Settings(_env_file=None, db_path=tmp_path / "selkie.db", data_dir=tmp_path / "data")
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    with client:
        db = get_connection(settings.db_path)
        yield client, lambda: get_user_preferences(db)
        db.close()


def _setup(client: TestClient, **data: str):
    return client.post("/welcome", data={"home_address": "Austin, TX"} | data)


def test_setup_says_the_address_is_sent_to_openstreetmap(app) -> None:
    page = app[0].get("/welcome").text
    assert "OpenStreetMap" in page
    assert "stays on this computer" not in page


@pytest.mark.parametrize("path", ["/welcome", "/settings"])
@pytest.mark.parametrize("field", ["min_hourly_pay", "full_time_min_hourly_pay", "min_monthly_take_home"])
def test_pay_boxes_accept_any_amount(app, path: str, field: str) -> None:
    tag = re.search(rf'<input id="{field}"[^>]*>', app[0].get(path).text)
    if tag is not None:
        assert 'step="any"' in tag.group(0)


def test_setup_with_unfindable_new_address_drops_old_point(app) -> None:
    client, prefs = app
    _setup(client)
    page = _setup(client, home_address="zzqqxxnotaplace").text
    assert "cannot find that address" in page
    assert prefs().home_lat is None and prefs().home_lng is None


def test_settings_new_address_never_keeps_old_point(app) -> None:
    client, prefs = app
    _setup(client)
    old = {"home_lat": str(prefs().home_lat), "home_lng": str(prefs().home_lng)}
    client.post("/settings/preferences", data=old | {"home_address": "Dallas, TX"})
    assert prefs().home_lat == 32.78
    old = {"home_lat": str(prefs().home_lat), "home_lng": str(prefs().home_lng)}
    page = client.post("/settings/preferences", data=old | {"home_address": "zzqqxx"}).text
    assert "Could not geocode" in page
    assert prefs().home_lat is None


def test_setup_can_remove_blocked_words(app) -> None:
    client, prefs = app
    _setup(client, blocked_titles="senior, sales")
    _setup(client, blocked_titles="sales")
    assert prefs().title_dealbreakers == ["sales"]
    _setup(client, blocked_titles="")
    assert prefs().title_dealbreakers == []


@pytest.mark.parametrize("path", ["/welcome", "/settings/preferences"])
def test_empty_number_box_keeps_the_old_value(app, path: str) -> None:
    client, prefs = app
    _setup(client, min_hourly_pay="30", max_drive_minutes="200", full_time_min_hourly_pay="40")
    client.post(
        path,
        data={"home_address": "Austin, TX", "min_hourly_pay": "", "max_drive_minutes": "",
              "full_time_min_hourly_pay": ""},
    )
    saved = prefs()
    assert (saved.min_hourly_pay, saved.full_time_min_hourly_pay, saved.max_drive_minutes) == (30, 40, 200)


def test_huge_numbers_get_a_clear_message(app) -> None:
    client, _ = app
    huge = "99999999999999999999"
    for resp in (_setup(client, max_drive_minutes=huge), client.get(f"/jobs/{huge}")):
        assert resp.status_code == 400
        assert "too large" in resp.text


def test_setup_refuses_an_address_of_only_spaces(app) -> None:
    client, prefs = app
    page = _setup(client, home_address="   ").text
    assert "Enter your city or address" in page
    assert "Setup saved" not in page


@pytest.mark.parametrize(
    "data",
    [
        {"min_drive_minutes": "90", "max_drive_minutes": "30"},
        {"min_hours_per_week": "40", "max_hours_per_week": "10"},
    ],
)
def test_settings_refuses_minimum_above_maximum(app, data: dict[str, str]) -> None:
    client, prefs = app
    before = prefs()
    page = client.post("/settings/preferences", data=data).text
    assert "cannot be more than" in page
    assert prefs() == before


def test_long_words_can_wrap_on_job_cards() -> None:
    css = Path("src/selkie/static/styles.css").read_text()
    assert re.search(r"\.glass-card\s*\{[^}]*overflow-wrap:\s*anywhere", css)


@pytest.mark.parametrize("longest", ["30", "10"])
def test_near_job_passes_after_setup(app, longest: str) -> None:
    client, prefs = app
    _setup(client, max_drive_minutes=longest)
    job = JobRecord(title="Clerk", url="https://example.com/j", drive_minutes=5.0)
    result = evaluate_job_against_preferences(job, prefs(), [])
    assert result.accepted, result.rejection_reasons


@pytest.mark.parametrize(
    "path,field",
    [
        ("/welcome", "max_drive_minutes"),
        ("/settings", "max_drive_minutes"),
        ("/settings", "min_drive_minutes"),
    ],
)
def test_whole_number_boxes_have_a_top_limit(app, path: str, field: str) -> None:
    tag = re.search(rf'<input [^>]*name="{field}"[^>]*>', app[0].get(path).text)
    assert tag is None or re.search(r'max="\d{1,6}"', tag.group(0))


@pytest.mark.parametrize(
    "url,data,stored",
    [
        ("/settings/avoid-zones", {"name": "   ", "lat": "30", "lng": "-97"}, "zones"),
        ("/profile/experience", {"company": "  ", "title": "Clerk"}, "experience"),
        ("/profile/experience", {"company": "Acme", "title": "  "}, "experience"),
        ("/profile/projects", {"name": "  "}, "projects"),
        ("/profile/education", {"institution": "  "}, "education"),
    ],
)
def test_blank_names_are_refused(app, url: str, data: dict[str, str], stored: str) -> None:
    client, _ = app
    db = get_connection(client.app.state.settings.db_path)

    def saved() -> int:
        if stored == "zones":
            return len(list_avoid_zones(db))
        return len(getattr(get_master_profile(db), stored))

    before = saved()
    page = client.post(url, data=data).text
    assert saved() == before
    assert "is necessary" in page
    db.close()


@pytest.mark.parametrize("path", ["/profile", "/settings"])
def test_name_boxes_refuse_only_spaces_in_the_browser(app, path: str) -> None:
    client, _ = app
    client.post("/profile/experience", data={"company": "Acme", "title": "Clerk"})
    client.post("/profile/projects", data={"name": "P"})
    client.post("/profile/education", data={"institution": "U"})
    page = client.get(path).text
    for tag in re.findall(r'<input [^>]*name="(?:name|company|title|institution)"[^>]*>', page):
        assert r'pattern=".*\S.*"' in tag, tag


def test_one_column_detail_grid_cannot_grow_past_the_screen(app) -> None:
    css = app[0].get("/static/styles.css").text
    rules = re.findall(r"\.detail-two-col \{[^}]*?grid-template-columns: ([^;]+);", css)
    assert rules and all("minmax(0" in rule for rule in rules)


def test_long_blocked_phrase_can_wrap(app) -> None:
    client, _ = app
    client.post("/settings/blocked-titles", data={"words": "senior manager director of sales"})
    button = re.search(r'<button [^>]*aria-label="Remove senior[^>]*>', client.get("/settings").text)
    assert button and "btn-wrap" in button.group(0)
    css = client.get("/static/styles.css").text
    assert re.search(r"\.btn-wrap \{[^}]*white-space: normal", css)
