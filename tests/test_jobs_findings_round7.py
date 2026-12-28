"""Behavior tests for the seventh jobs tester report: keys, scans, schedules, pay, links."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from playwright.sync_api import sync_playwright

from selkie.models import JobRecord, JobStatus
from test_jobs_findings import _browser_page, _scan
from test_jobs_findings_round5 import _jobs
from test_tester_findings import _add_job, _live, _status
from test_web_app import _make_client


@pytest.mark.parametrize("key", ["a", "l"])
@pytest.mark.parametrize(("path", "status"), [("/", "queued"), ("/review", "drafting")])
def test_quick_key_warns_before_losing_typing(
    tmp_path: Path, path: str, status: str, key: str
) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(
        settings.db_path,
        status=status,
        ai_day_to_day="Shelve.",
        ai_requirements="None.",
        ai_people_score=2,
        user_enjoyability=7.0,
        hourly_min=20.0,
        hourly_max=20.0,
        hours_per_week_min=20.0,
        hours_per_week_max=20.0,
    )
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}{path}")
        # An edit in a box that the quick form does not send.
        page.evaluate(
            "document.body.insertAdjacentHTML('beforeend', '<input id=typed>');"
            "document.getElementById('typed').value = 'Night Clerk'"
        )
        if path == "/review":
            page.keyboard.press("7")
        asked: list[str] = []
        page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        page.keyboard.press(key)
        page.wait_for_timeout(700)
        assert len(asked) == 1
        assert page.input_value("#typed") == "Night Clerk"
    assert _status(settings.db_path, job_id) == status


@pytest.mark.parametrize("rows", [[{"id": "1", "title": "Cashier"}], [{"id": "1", "title": "Cashier", "min_amount": 1}]])
def test_scan_stops_when_a_round_finds_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> None:
    client, _ = _make_client(tmp_path)
    monkeypatch.setattr("jobspy.scrape_jobs", lambda **kw: pd.DataFrame(rows))
    state = _scan(client)
    client.post("/jobs/scan/stop")
    assert state["running"] is False
    assert state["rounds"] == 2


def test_scan_reads_past_a_page_of_already_saved_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _make_client(tmp_path)
    pages = [{"id": "1", "title": "Cashier"}, {"id": "2", "title": "Stocker"}]
    monkeypatch.setattr(
        "jobspy.scrape_jobs",
        lambda **kw: pd.DataFrame(pages[kw["offset"] // 12 : kw["offset"] // 12 + 1]),
    )
    _add_job(settings.db_path, external_id="indeed:1", title="Cashier")
    _scan(client)
    assert {job.title for job in _jobs(settings.db_path)} == {"Cashier", "Stocker"}


@pytest.mark.parametrize(
    ("description", "full_time"),
    [
        ("This is a full-time position. $16/hr", True),
        ("Full time role at the front desk.", True),
        ("Part-time now, may become a full-time position.", False),
        ("Full-time students are welcome.", False),
        ("This is a full-time position, 20 hours per week.", False),
    ],
)
def test_full_time_is_read_from_the_description(description: str, full_time: bool) -> None:
    hours = 20.0 if "20 hours" in description else None
    job = JobRecord(title="Clerk", description=description, hours_per_week_min=hours)
    assert job.is_full_time is full_time


@pytest.mark.parametrize(
    ("description", "hourly"),
    [
        ("Pay $900 per month. 20 hours per week", 10.38),
        ("Pay $100 per week. 10 hours per week", 10.0),
        ("$600/wk", 15.0),
        ("$2,600 monthly", 15.0),
        ("$31,200 per year. 20 hours per week", 15.0),
    ],
)
def test_weekly_and_monthly_pay_become_hourly(
    tmp_path: Path, description: str, hourly: float
) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/add", data={"url": "https://x.com/p", "title": "Clerk", "description": description})
    [job] = _jobs(settings.db_path)
    assert (job.hourly_min, job.hourly_max) == (hourly, hourly)


@pytest.mark.parametrize(
    ("again", "saved"),
    [("HTTPS://X.com/a", 1), ("https://X.COM/a/", 1), ("https://x.com/A", 2)],
)
def test_same_link_in_other_capitals_is_refused(tmp_path: Path, again: str, saved: int) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/jobs/add", data={"url": "https://x.com/a", "title": "Clerk"})
    client.post("/jobs/add", data={"url": again, "title": "Clerk"})
    assert len(_jobs(settings.db_path)) == saved
    assert {job.status for job in _jobs(settings.db_path)} == {JobStatus.QUEUED}
