"""Behavior tests for the jobs tester report: map, filters, scan, add job, search, and job cards."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest
from playwright.sync_api import sync_playwright

from selkie.db import get_connection, init_db, list_jobs
from selkie.models import JobRecord, JobStatus, MasterProfile, UserPreferences
from selkie.services import scraper
from selkie.services.filters import blocked_title_word, evaluate_job_against_preferences
from test_tester_findings import _add_job, _live, _status
from test_web_app import _make_client


def _reasons(prefs: UserPreferences | None = None, **job: Any) -> list[str]:
    values = {"title": "Clerk", **job}
    return evaluate_job_against_preferences(
        JobRecord(**values), prefs or UserPreferences(), [], profile=MasterProfile()
    ).rejection_reasons


def _count(db_path: Path, query: str = "") -> int:
    conn = get_connection(db_path)
    try:
        return len(list_jobs(conn, query=query))
    finally:
        conn.close()


def _board(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | Exception) -> None:
    def fake(**kwargs: Any) -> pd.DataFrame:
        if isinstance(rows, Exception):
            raise rows
        return pd.DataFrame(rows if kwargs["offset"] == 0 else [])

    monkeypatch.setattr(scraper.jobspy, "scrape_jobs", fake)


def _scan(client: Any) -> dict[str, Any]:
    client.post("/jobs/scan")
    deadline = time.time() + 10
    while (state := client.get("/jobs/scan/status").json())["running"] and time.time() < deadline:
        time.sleep(0.02)
    return state


def _browser_page(pw: Any, base: str) -> Any:
    context = pw.chromium.launch().new_context()
    context.add_cookies([{"name": "selkie_skip_welcome", "value": "1", "url": base}])
    return context.new_page()


# 1
def test_job_title_in_map_popup_is_plain_text(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    title = '<img src=x onerror="window.PWNED=1">Clerk'
    _add_job(settings.db_path, title=title, lat=30.3, lng=-97.7, drive_minutes=20.0)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        page.click(".text-action-btn.focus-map-btn")
        page.wait_for_selector(".leaflet-popup-content")
        page.wait_for_timeout(300)
        assert title in page.inner_text(".leaflet-popup-content")
        assert page.evaluate("window.PWNED") is None


# 2
@pytest.mark.parametrize(
    "job",
    [
        {"description": "Located in Baltimore, MD 21201. Shelve books."},
        {"description": "Our store in Rockville, MD needs help."},
        {"description": "Ask our attorney team if you have questions."},
        {"title": "Attorney Office Clerk"},
    ],
)
def test_maryland_and_passing_attorney_mentions_are_not_licenses(job: dict[str, str]) -> None:
    assert _reasons(**job) == []


@pytest.mark.parametrize(
    "job",
    [
        {"title": "Staff Attorney"},
        {"description": "Must be a licensed attorney."},
        {"description": "MD degree required."},
        {"description": "MD/DO needed for this clinic."},
    ],
)
def test_real_medical_and_legal_licenses_still_reject(job: dict[str, str]) -> None:
    assert _reasons(**job)


# 3
@pytest.mark.parametrize("status", [JobStatus.APPLIED, JobStatus.INTERVIEWING, JobStatus.OFFER])
def test_sent_applications_cannot_be_rejected_or_sent_back(tmp_path: Path, status: JobStatus) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=status)
    page = client.get(f"/?status={status}").text
    assert f"/jobs/{job_id}/reject" not in page
    assert f"/jobs/{job_id}/shortlist" not in page
    for action in ("reject", "shortlist", "approve"):
        client.post(f"/jobs/{job_id}/{action}")
        assert _status(settings.db_path, job_id) == status


# 4
def test_short_dealbreaker_matches_whole_words_only() -> None:
    prefs = UserPreferences(dealbreakers=["rn"])
    assert _reasons(prefs, description="Return books to shelves.") == []
    assert _reasons(prefs, description="Work beside an RN.")


# 5
def test_deleted_job_stays_deleted_after_a_new_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    row = {"id": "b1", "title": "Clerk", "job_url": "https://a/1"}
    _board(monkeypatch, [row])
    _scan(client)
    conn = get_connection(settings.db_path)
    job_id = list_jobs(conn)[0].id
    conn.close()
    client.post(f"/jobs/{job_id}/delete")
    _board(monkeypatch, [row, {**row, "id": "other-board-id"}])
    _scan(client)
    assert _count(settings.db_path) == 0


# 6
def test_scan_says_when_every_job_board_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _make_client(tmp_path)
    _board(monkeypatch, RuntimeError("boom"))
    assert "boom" in (_scan(client)["last_error"] or "")
    assert "Scan failed" in client.get("/").text


# 7
def test_scan_progress_does_not_erase_typing(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    accepted = {"n": 0}

    def status(route: Any) -> None:
        accepted["n"] += 1
        route.fulfill(
            json={"running": True, "stopping": False, "rounds": 1, "accepted": accepted["n"],
                  "enriched": 0, "scraped": 9, "pending_overviews": 0}
        )

    with _live(client.app) as base, sync_playwright() as pw:
        ctrl = client.app.state
        page = _browser_page(pw, base)
        page.route("**/jobs/scan/status", status)
        client.get("/jobs/scan/status")
        ctrl.scan_controller.running = True
        page.goto(f"{base}/")
        page.click("summary")
        page.fill("#add-title", "Half typed")
        page.wait_for_timeout(4500)
        assert page.input_value("#add-title") == "Half typed"
        page.fill("#add-title", "")
        page.locator("#add-title").blur()
        with page.expect_navigation(timeout=5000):
            pass
        ctrl.scan_controller.running = False


# 8
@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        ("Pay $18/hr - $22/hr", 18.0, 22.0),
        ("Pay $18 \u2013 $22/hr", 18.0, 22.0),
        ("Pay $18-22 hourly", 18.0, 22.0),
        ("Salary $45,000 a year", 21.63, 21.63),
        ("Salary $45k - $52k per year", 21.63, 25.0),
        ("$500 signing bonus. $20 an hour.", 20.0, 20.0),
    ],
)
def test_add_job_reads_pay(tmp_path: Path, text: str, low: float, high: float) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/add", data={"url": "https://a/1", "title": "Clerk", "description": text})
    conn = get_connection(settings.db_path)
    job = list_jobs(conn)[0]
    conn.close()
    assert (job.hourly_min, job.hourly_max) == (low, high)


# 9
def test_scan_skips_a_job_added_by_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/add", data={"url": "https://a/2", "title": "Clerk"})
    _board(monkeypatch, [{"id": "b2", "title": "Clerk", "job_url": "https://a/2"}])
    _scan(client)
    assert _count(settings.db_path) == 1


# 10
def test_search_finds_accented_text_and_treats_wildcards_as_text(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    init_db(db)
    _add_job(db, title="\u00dcnal \u00c9clair")
    assert _count(db, "\u00c9clair") == 1
    assert _count(db, "\u00fcnal") == 1
    assert _count(db, "%") == 0
    assert _count(db, "_") == 0


# 11
def test_add_job_refuses_non_web_links(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    resp = client.post(
        "/jobs/add", data={"url": "javascript:alert(1)", "title": "Clerk"}, follow_redirects=False
    )
    assert "notice_type=error" in resp.headers["location"]
    assert _count(settings.db_path) == 0


def test_stored_or_scraped_code_link_is_dropped() -> None:
    assert JobRecord(title="x", url="javascript:alert(1)").url is None
    assert JobRecord(title="x", url="HTTPS://a/1").url == "HTTPS://a/1"


# 12
@pytest.mark.parametrize("button", ["form.quick-no-form button", "form.quick-approve-form button"])
def test_card_actions_keep_the_filters(tmp_path: Path, button: str) -> None:
    client, settings = _make_client(tmp_path)
    _add_job(settings.db_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/?sort=newest&q=Clerk")
        with page.expect_navigation():
            page.click(button)
        query = parse_qs(urlsplit(page.url).query)
        assert query["sort"] == ["newest"] and query["q"] == ["Clerk"]
        assert len(query["notice"]) == 1


# 13
def test_blocked_word_matches_es_plurals() -> None:
    assert blocked_title_word("Coaches needed", ["coach"]) == "coach"
    assert blocked_title_word("Child Cares Aide", ["car"]) is None
