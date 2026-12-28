"""Behavior tests for the sixth jobs tester report: scans, samples, keys, links, blocked words."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from playwright.sync_api import sync_playwright

from selkie.db import get_connection, list_recent_rejections
from selkie.llm.client import LLMClient
from selkie.models import JobStatus
from selkie.services.filters import blocked_title_word
from test_jobs_findings import _browser_page, _scan
from test_jobs_findings_round5 import _jobs
from test_tester_findings import _add_job, _live, _status
from test_web_app import _make_client


def _scan_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_first: Callable[[Any, int], None]
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Scan three postings, running `during_first` while the AI reads the first one."""
    client, settings = _make_client(tmp_path)
    rows = [{"id": str(n), "title": f"Cashier {n}", "site": "indeed"} for n in (1, 2, 3)]
    monkeypatch.setattr(
        "jobspy.scrape_jobs",
        lambda **kw: pd.DataFrame(rows if kw["offset"] == 0 and kw["site_name"] == ["indeed"] else []),
    )
    calls: list[int] = []

    def _complete(self: LLMClient, *a: Any, **k: Any) -> dict[str, Any]:
        if not calls:
            calls.append(1)
            during_first(client, _jobs(settings.db_path)[0].id)
        return {"qualified": True, "ai_fit_score": 6}

    monkeypatch.setattr(LLMClient, "is_configured", property(lambda self: True))
    monkeypatch.setattr(LLMClient, "complete_json", _complete)
    state = _scan(client)
    return state, sorted((job.title, job.status) for job in _jobs(settings.db_path))


def test_delete_during_scan_keeps_the_scan_going(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, jobs = _scan_with(tmp_path, monkeypatch, lambda c, jid: c.post(f"/jobs/{jid}/delete"))
    assert state["last_error"] is None
    assert jobs == [("Cashier 2", JobStatus.QUEUED), ("Cashier 3", JobStatus.QUEUED)]


def test_word_blocked_during_scan_rejects_later_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, jobs = _scan_with(
        tmp_path,
        monkeypatch,
        lambda c, _: c.post("/settings/blocked-titles", data={"words": "cashier"}),
    )
    assert [status for _, status in jobs] == [JobStatus.REJECTED] * 3


def test_clear_samples_keeps_an_applied_sample(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/seed-sample")
    kept = _jobs(settings.db_path)[0]
    client.post(f"/jobs/{kept.id}/status", data={"status": "applied"})
    assert _status(settings.db_path, kept.id) == JobStatus.APPLIED
    client.post("/jobs/clear-samples")
    assert [job.id for job in _jobs(settings.db_path)] == [kept.id]
    assert 'action="/jobs/clear-samples"' not in client.get("/").text


@pytest.mark.parametrize(("path", "status"), [("/", "queued"), ("/review", "drafting")])
def test_reject_key_saves_the_typed_reason(tmp_path: Path, path: str, status: str) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(
        settings.db_path,
        status=status,
        ai_day_to_day="Shelve.",
        ai_requirements="None.",
        ai_people_score=2,
    )
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}{path}")
        page.click(".toggle-reject-btn")
        page.fill(".reject-drawer input[name=note]", "too loud")
        page.click(".reject-drawer .field-label")
        page.keyboard.press("l")
        page.wait_for_timeout(500)
        assert page.input_value(".reject-drawer input[name=note]") == "too loud"
        assert _status(settings.db_path, job_id) == status
        with page.expect_navigation():
            page.keyboard.press("a")
    assert _status(settings.db_path, job_id) == JobStatus.REJECTED
    conn = get_connection(settings.db_path)
    try:
        assert [r.note for r in list_recent_rejections(conn)] == ["too loud"]
    finally:
        conn.close()


@pytest.mark.parametrize("url", ["ftp://a.com/x", "https://"])
def test_bad_job_link_keeps_the_typed_text(tmp_path: Path, url: str) -> None:
    client, settings = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        page.click("summary:has-text('Add a job you found')")
        page.fill("#add-url", url)
        page.fill("#add-title", "Clerk")
        page.fill("#add-description", "Long text I typed.")
        page.click("button:has-text('Add to queue')")
        page.wait_for_timeout(500)
        assert page.input_value("#add-description") == "Long text I typed."
    assert _jobs(settings.db_path) == []


@pytest.mark.parametrize("url", ["https://", "http:///path", "https://?q=1", "https://[bad"])
def test_link_without_a_website_is_refused(tmp_path: Path, url: str) -> None:
    client, settings = _make_client(tmp_path)
    notice = client.post("/jobs/add", data={"url": url, "title": "Clerk"}).url.params["notice"]
    assert "http" in notice
    assert _jobs(settings.db_path) == []


@pytest.mark.parametrize(
    ("title", "word"),
    [
        ("Night-Shift Clerk", "night shift"),
        ("Night Shift Clerk", "night-shift"),
        ("Nannies wanted", "nanny"),
        ("Nanny wanted", "nanny"),
        ("Toy Boys", "boy"),
    ],
)
def test_blocked_word_matches_simple_variations(title: str, word: str) -> None:
    assert blocked_title_word(title, [word]) == word


def test_blocked_word_still_needs_a_whole_word() -> None:
    assert blocked_title_word("Nightshift Clerk", ["night shift"]) is None
    assert blocked_title_word("Nannite Lab", ["nanny"]) is None
