"""Behavior tests for the eighth jobs tester report: scan end, schedules, pay, hours, stages."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from playwright.sync_api import expect, sync_playwright

from selkie.db import get_connection, list_jobs
from selkie.models import JobRecord, UserPreferences
from selkie.services.filters import evaluate_job_against_preferences
from selkie.services.scraper import parse_hours_from_description
from test_jobs_findings import _browser_page
from test_jobs_findings_round5 import _jobs
from test_tester_findings import _add_job, _live
from test_web_app import _make_client


def test_finished_scan_says_so_and_keeps_typing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _make_client(tmp_path)

    def slow(**kwargs: Any) -> pd.DataFrame:
        time.sleep(1.5)
        return pd.DataFrame()

    monkeypatch.setattr("jobspy.scrape_jobs", slow)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        page.click("#scan-jobs-btn")
        page.wait_for_selector("#scan-status-title")
        page.evaluate(
            "document.body.insertAdjacentHTML('beforeend', '<input id=typed>');"
            "document.getElementById('typed').value = 'zzz'"
        )
        expect(page.locator("#scan-status-title")).to_contain_text("Scan finished", timeout=15000)
        expect(page.locator("#scan-loading-card button")).to_be_hidden()
        expect(page.locator("#stop-scan-btn")).to_be_hidden()
        assert page.input_value("#typed") == "zzz"


def test_schedule_filter_agrees_with_the_card(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _add_job(settings.db_path, description="This is a full-time position. $40/hr")
    conn = get_connection(settings.db_path)
    try:
        assert len(list_jobs(conn, schedule="full_time")) == 1
        assert list_jobs(conn, schedule="part_time") == []
    finally:
        conn.close()


def test_added_full_time_job_gets_monthly_pay(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    client.post(
        "/jobs/add",
        data={"url": "https://x.com/ft", "title": "Clerk", "description": "This is a full-time position. $40/hr"},
    )
    [job] = _jobs(settings.db_path)
    assert job.monthly_net_max is not None and job.monthly_net_max > 4000


def test_between_x_and_y_hours_is_a_range() -> None:
    text = "Schedule is between 10 and 15 hours per week."
    assert parse_hours_from_description(text) == (10.0, 15.0)
    prefs = UserPreferences(min_hours_per_week=5, max_hours_per_week=12, min_monthly_take_home=0)
    job = JobRecord(title="Clerk", hours_per_week_min=10.0, hours_per_week_max=15.0)
    assert evaluate_job_against_preferences(job, prefs, []).accepted


def test_review_stage_is_named_review_and_can_be_filtered(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status="drafting")
    every = client.get("/?status=all").text
    assert '<span class="pill">Review</span>' in every
    assert "Drafting" not in every + client.get(f"/jobs/{job_id}").text
    assert f"job-card-{job_id}" in client.get("/?status=drafting").text
    assert '<option value="drafting" selected>Review</option>' in client.get("/?status=drafting").text


def test_card_says_full_time_when_the_filter_does(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _add_job(settings.db_path, employment_type="Part-time", hours_per_week_min=35.0, hours_per_week_max=40.0)
    page = client.get("/?schedule=full_time").text
    assert "<span>Full-time</span>" in page
    assert "<span>Part-time</span>" not in page


def test_stage_notice_says_review(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status="drafting")
    reply = client.post(f"/jobs/{job_id}/status", data={"status": "drafting"})
    assert "Drafting" not in reply.text
    assert "to Review." in reply.text
