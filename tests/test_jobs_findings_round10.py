"""Behavior tests for the tenth jobs tester report: false license gates, add-job places, old messages."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from selkie.db import add_avoid_zone, get_connection, update_user_preferences
from selkie.models import AvoidZone, JobRecord, MasterProfile, UserPreferences
from selkie.services.filters import check_unmet_credentials
from test_jobs_findings import _browser_page
from test_tester_findings import _live
from test_web_app import _make_client


def _gate(description: str) -> str | None:
    job = JobRecord(external_id="t:1", title="Stock Clerk", company="Acme", description=description)
    return check_unmet_credentials(job, MasterProfile())


@pytest.mark.parametrize(
    "text",
    [
        "No CDL required. 15 hours per week",
        "No bachelor's degree required",
        "We do not ask for a minimum of 3 years experience.",
        "You will greet guests and support our RN team.",
        "CDL not required.",
        "No degree or CDL needed.",
        "You don't need a CDL.",
    ],
)
def test_a_mention_is_not_a_requirement(text: str) -> None:
    assert _gate(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "CDL required.",
        "No experience needed. Must be a registered nurse.",
        "No experience needed, CDL required.",
        "No CDL for helpers. Drivers must hold a CDL.",
        "Do not apply without a CDL.",
        "No phone calls CDL required",
        "Support our customers as an RN.",
        "RN team lead",
        "Minimum of 3 years experience.",
    ],
)
def test_a_requirement_still_gates(text: str) -> None:
    assert _gate(text) is not None


@pytest.mark.parametrize(
    ("minutes", "with_zone", "reason"),
    [(5.0, True, "Inside avoid zone: Mall"), (15.0, False, "exceeds 10 min maximum")],
)
def test_added_job_honors_places_and_drive_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minutes: float, with_zone: bool, reason: str
) -> None:
    client, settings = _make_client(tmp_path)
    conn = get_connection(settings.db_path)
    try:
        update_user_preferences(
            conn, UserPreferences(home_address="x", home_lat=30.2, home_lng=-97.7, max_drive_minutes=10)
        )
        if with_zone:
            add_avoid_zone(conn, AvoidZone(name="Mall", lat=30.3, lng=-97.7, radius_miles=3))
    finally:
        conn.close()
    monkeypatch.setattr("selkie.routes.triage.geocode_address", lambda *a: (30.3, -97.7, "Mall"))
    monkeypatch.setattr("selkie.routes.triage.compute_drive_minutes", lambda *a, **k: minutes)
    page = client.post(
        "/jobs/add", data={"url": "https://example.com/z", "title": "Zone job", "location": "Mall"}
    ).text
    assert "Added Zone job to Rejected." in page
    assert reason in page


def test_message_does_not_come_back_on_reload(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        page.click("text=Add a job you found")
        page.fill("#add-url", "https://example.com/a")
        page.fill("#add-title", "Clerk")
        page.press("#add-title", "Enter")
        expect(page.locator("#selkie-toast")).to_be_visible()
        page.reload()
        expect(page.locator("#selkie-toast")).to_have_count(0)


def test_scan_stopped_shows_one_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _make_client(tmp_path)

    def stop_midway(*args, **kwargs):
        client.post("/jobs/scan/stop")
        return {"scraped": 0, "accepted": 0, "filtered_out": 0, "duplicates": 0}

    monkeypatch.setattr("selkie.routes.triage.scrape_and_ingest", stop_midway)
    client.post("/jobs/scan", follow_redirects=False)
    while client.get("/jobs/scan/status").json()["running"]:
        pass
    assert "Scan stopped." in client.get("/").text
    later = client.get("/?sort=newest").text
    assert "Scan stopped." not in later
    assert "found 0 jobs" not in later
