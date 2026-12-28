"""Behavior tests for the second jobs tester report: hours, scan, dealbreakers, delete, add by link."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from selkie.db import delete_job, get_connection, list_jobs
from selkie.models import JobRecord, JobStatus
from selkie.services.scraper import parse_hours_from_description
from test_jobs_findings import _board, _browser_page, _scan
from test_tester_findings import _add_job, _live, _status
from test_web_app import _make_client

_ROW = {
    "id": "1",
    "site": "indeed",
    "title": "Clerk",
    "job_url": "https://x.example/1",
    "min_amount": 22,
    "max_amount": 24,
    "interval": "hourly",
    "description": "Cold calling. 15 hours per week.",
}


def _jobs(db_path: Path) -> list[JobRecord]:
    conn = get_connection(db_path)
    try:
        return list_jobs(conn)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        (
            "We offer 2 to 4 hours of paid sick leave each month. Schedule: 15 hours per week.",
            (15.0, 15.0),
        ),
        ("Earn 2-4 hours of PTO per month. 15 to 20 hours each week.", (15.0, 20.0)),
        ("You get 2 to 4 hours of paid sick leave each month.", (None, None)),
        ("Schedule is 12-16 hours, day shift.", (12.0, 16.0)),
        ("Shifts run 4-6 hours per day, 20 hours a week.", (20.0, 20.0)),
    ],
)
def test_weekly_hours_ignore_leave_and_other_periods(
    text: str, hours: tuple[float | None, float | None]
) -> None:
    assert parse_hours_from_description(text) == hours


def test_scanned_jobs_get_a_summary_and_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _make_client(tmp_path)
    _board(monkeypatch, [_ROW])
    state = _scan(client)
    assert state["enriched"] == 1
    job = _jobs(settings.db_path)[0]
    assert job.ai_day_to_day
    assert job.ai_fit_score is not None


def test_new_dealbreaker_rejects_queued_jobs(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    queued = _add_job(settings.db_path, description="Lots of cold calling.")
    other = _add_job(settings.db_path, external_id="t:2", description="Shelve books.")
    client.post("/settings/preferences", data={"dealbreakers": "cold calling"})
    assert _status(settings.db_path, queued) == JobStatus.REJECTED
    assert _status(settings.db_path, other) == JobStatus.QUEUED


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"title": "Senior Cook"}, "title_dealbreakers"),
        ({"title": "Cook", "description": "Senior living home."}, "dealbreakers"),
    ],
)
def test_job_added_by_link_respects_blocked_words(
    tmp_path: Path, data: dict[str, str], field: str
) -> None:
    client, settings = _make_client(tmp_path)
    if field == "title_dealbreakers":
        client.post("/settings/blocked-titles", data={"words": "senior"})
    else:
        client.post("/settings/preferences", data={"dealbreakers": "senior"})
    response = client.post("/jobs/add", data={"url": "https://x.example/9", **data})
    assert [job.status for job in _jobs(settings.db_path)] == [JobStatus.REJECTED]
    assert "senior" in response.url.params["notice"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://x.example/10", "https://x.example/10/"),
        ("https://x.example/10/", "https://x.example/10"),
    ],
)
def test_same_link_with_a_slash_is_one_job(tmp_path: Path, first: str, second: str) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/add", data={"url": first, "title": "Cook"})
    client.post("/jobs/add", data={"url": second, "title": "Cook"})
    assert len(_jobs(settings.db_path)) == 1


def test_scan_skips_a_deleted_link_with_a_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, url="https://x.example/1/")
    conn = get_connection(settings.db_path)
    delete_job(conn, job_id)
    conn.close()
    _board(monkeypatch, [_ROW])
    _scan(client)
    assert _jobs(settings.db_path) == []


def test_empty_scan_says_it_found_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _make_client(tmp_path)
    client.cookies.set("selkie_skip_welcome", "1")
    assert "found 0 jobs" not in client.get("/").text
    _board(monkeypatch, [])
    _scan(client)
    assert "found 0 jobs" in client.get("/").text


def test_quick_block_keeps_filters(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    client.cookies.set("selkie_skip_welcome", "1")
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/?status=all&sort=newest")
        page.fill("#quick-block", "senior")
        with page.expect_navigation():
            page.click("#quick-block + button")
        assert "status=all" in page.url
        assert "sort=newest" in page.url
        assert "Removed 0" in page.inner_text("body")


def test_delete_asks_first(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/jobs/{job_id}")
        messages: list[str] = []
        page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        page.click("text=Delete")
        page.wait_for_timeout(300)
        assert messages
        assert len(_jobs(settings.db_path)) == 1
        page.once("dialog", lambda d: d.accept())
        with page.expect_navigation():
            page.click("text=Delete")
        assert _jobs(settings.db_path) == []


def test_holding_the_reject_key_rejects_one_job(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    for n in range(3):
        _add_job(settings.db_path, external_id=f"t:{n}")
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        with page.expect_navigation():
            page.keyboard.down("a")
        for _ in range(2):
            page.keyboard.down("a")
            page.wait_for_timeout(500)
        assert [j.status for j in _jobs(settings.db_path)].count(JobStatus.REJECTED) == 1


def test_holding_the_reject_key_on_review_rejects_one_job(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    for n in range(3):
        _add_job(settings.db_path, external_id=f"t:{n}", status=JobStatus.DRAFTING)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/review")
        with page.expect_navigation():
            page.keyboard.down("a")
        for _ in range(2):
            page.keyboard.down("a")
            page.wait_for_timeout(500)
        assert [j.status for j in _jobs(settings.db_path)].count(JobStatus.REJECTED) == 1
