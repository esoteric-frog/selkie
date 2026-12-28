"""Behavior tests for the fifth jobs tester report: threads, AI rejects, pay, hours, keys, map, text."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import sync_playwright

from selkie.db import get_connection, list_jobs
from selkie.llm.client import LLMClient
from selkie.models import JobRecord, JobStatus
from selkie.services.scraper import parse_hours_from_description
from test_jobs_findings import _browser_page, _scan
from test_tester_findings import _add_job, _live, _status
from test_web_app import _make_client


def _jobs(db_path: Path) -> list[JobRecord]:
    conn = get_connection(db_path)
    try:
        return list_jobs(conn)
    finally:
        conn.close()


def _add(client, description: str = ""):
    return client.post(
        "/jobs/add",
        data={"url": "https://ex.com/p1", "title": "Clerk", "description": description},
    )


def test_pages_load_when_requests_arrive_together(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, ThreadPoolExecutor(6) as pool:
        cookies = {"selkie_skip_welcome": "1"}
        codes = list(
            pool.map(lambda _: httpx.get(f"{base}/?notice=x", cookies=cookies).status_code, range(60))
        )
    assert codes == [200] * 60


def test_ai_rejection_on_add_says_rejected_and_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(LLMClient, "is_configured", property(lambda self: True))
    monkeypatch.setattr(
        LLMClient,
        "complete_json",
        lambda self, *a, **k: {"qualified": False, "disqualifier_reason": "Needs a nursing license"},
    )
    client, settings = _make_client(tmp_path)
    notice = _add(client).url.params["notice"]
    assert [job.status for job in _jobs(settings.db_path)] == [JobStatus.REJECTED]
    assert "to Rejected" in notice
    assert "Needs a nursing license" in notice
    assert "queue" not in notice


@pytest.mark.parametrize(
    ("text", "pay"),
    [
        ("$20+/hour", (20.0, 20.0)),
        ("$20+ per hour", (20.0, 20.0)),
        ("$50-60k per year", (24.04, 28.85)),
        ("$50 to $60K annually", (24.04, 28.85)),
    ],
)
def test_common_pay_text_is_read(tmp_path: Path, text: str, pay: tuple[float, float]) -> None:
    client, settings = _make_client(tmp_path)
    _add(client, text)
    job = _jobs(settings.db_path)[0]
    assert (job.hourly_min, job.hourly_max) == pytest.approx(pay, abs=0.01)


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("20 hours weekly", (20.0, 20.0)),
        ("40+ hours a week", (40.0, 40.0)),
        ("30+ hrs weekly", (30.0, 30.0)),
        ("15-20 hours weekly", (15.0, 20.0)),
        ("2-4 hours of PTO. 15 to 20 hours weekly.", (15.0, 20.0)),
    ],
)
def test_common_hours_text_is_read(text: str, hours: tuple[float, float]) -> None:
    assert parse_hours_from_description(text) == hours


@pytest.mark.parametrize("focus_lost", [False, True])
def test_reject_key_uses_the_card_whose_reason_box_is_open(
    tmp_path: Path, focus_lost: bool
) -> None:
    client, settings = _make_client(tmp_path)
    ids = [_add_job(settings.db_path, external_id=f"t:{n}") for n in range(3)]
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        second = page.locator(".triage-list article").nth(1)
        second_id = int(second.get_attribute("data-job-id"))
        second.locator(".toggle-reject-btn").click()
        if focus_lost:
            page.evaluate("document.activeElement.blur()")
        with page.expect_navigation():
            page.keyboard.press("a")
    rejected = [i for i in ids if _status(settings.db_path, i) == JobStatus.REJECTED]
    assert rejected == [second_id]


def test_blocked_map_tool_leaves_keys_and_scan_progress_working(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.route("**/unpkg.com/**", lambda route: route.abort())
        polls: list[str] = []
        page.route(
            "**/jobs/scan/status",
            lambda route: (
                polls.append(route.request.url),
                route.fulfill(json={"running": True, "stopping": False, "rounds": 7,
                                    "accepted": 0, "enriched": 0, "scraped": 3}),
            ),
        )
        from selkie.routes.triage import _ScanController

        ctrl = client.app.state.scan_controller = _ScanController()
        ctrl.running = True
        page.goto(f"{base}/")
        page.wait_for_selector("#scan-status-detail:has-text('Round 7')", timeout=6000)
        with page.expect_navigation():
            page.keyboard.press("l")
    assert _status(settings.db_path, job_id) != JobStatus.QUEUED


@pytest.mark.parametrize("sample", [False, True])
def test_empty_list_names_only_buttons_on_the_page(tmp_path: Path, sample: bool) -> None:
    client, settings = _make_client(tmp_path)
    if not sample:
        _add_job(settings.db_path)
    page = client.get("/?q=zzzz").text
    assert ("Sample jobs" in page) is sample


def test_stopped_scan_says_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _make_client(tmp_path)

    def stop_midway(*args, **kwargs):
        client.post("/jobs/scan/stop")
        return {"scraped": 0, "accepted": 0, "filtered_out": 0, "duplicates": 0}

    monkeypatch.setattr("selkie.routes.triage.scrape_and_ingest", stop_midway)
    _scan(client)
    page = client.get("/").text
    assert "Scan stopped." in page
    assert "found 0 jobs" not in page

    monkeypatch.setattr(
        "selkie.routes.triage.scrape_and_ingest",
        lambda *a, **k: {"scraped": 0, "accepted": 0, "filtered_out": 0, "duplicates": 0},
    )
    _scan(client)
    assert "Scan stopped." not in client.get("/").text


def test_review_reject_key_uses_the_card_whose_reason_box_is_open(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    ids = [
        _add_job(settings.db_path, external_id=f"t:{n}", status=JobStatus.DRAFTING)
        for n in range(3)
    ]
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/review")
        second = page.locator("#review-list article").nth(1)
        second_id = int(second.get_attribute("data-job-id"))
        second.locator(".toggle-reject-btn").click()
        page.evaluate("document.activeElement.blur()")
        with page.expect_navigation():
            page.keyboard.press("a")
    rejected = [i for i in ids if _status(settings.db_path, i) == JobStatus.REJECTED]
    assert rejected == [second_id]
