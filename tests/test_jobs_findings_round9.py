"""Behavior tests for the ninth jobs tester report: benefit money, open boxes, re-reject, list marks."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from playwright.sync_api import expect, sync_playwright

from selkie.db import get_connection, list_recent_rejections
from selkie.routes.triage import _parse_hourly_pay_from_description
from selkie.services.filters import blocked_title_word
from test_jobs_findings import _browser_page
from test_tester_findings import _add_job, _live
from test_web_app import _make_client


@pytest.mark.parametrize(
    ("text", "pay"),
    [
        ("Up to $12,000 per year in tuition help. Pay is $22 an hour.", 22.0),
        ("$1,000 per month housing stipend. Pay $22/hour.", 22.0),
        ("Tuition reimbursement up to $5,250 per year. $22/hr", 22.0),
        ("Housing stipend of $1,000 per month. Pay $22/hour.", 22.0),
        ("Pay is $22 an hour, plus tuition help.", 22.0),
        ("Salary $45,760 per year with tuition reimbursement.", 22.0),
        ("Up to $12,000 per year in tuition help.", None),
    ],
)
def test_benefit_money_is_not_pay(text: str, pay: float | None) -> None:
    assert _parse_hourly_pay_from_description(text) == (pay, pay)


@pytest.mark.parametrize("word", ["- sales", "• sales", "* sales", "•sales", "1. sales"])
def test_list_mark_is_not_part_of_a_blocked_word(word: str) -> None:
    assert blocked_title_word("Inside Sales", [word]) == "sales"


def test_scan_leaves_open_boxes_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)

    def slow(**kwargs: Any) -> pd.DataFrame:
        time.sleep(1.5)
        return pd.DataFrame()

    monkeypatch.setattr("jobspy.scrape_jobs", slow)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/")
        page.click("#scan-jobs-btn")
        page.wait_for_selector("#scan-status-title")
        page.click("text=Add a job you found")
        page.click(f"#job-card-{job_id} .toggle-reject-btn")
        expect(page.locator("#scan-loading-card")).to_be_hidden(timeout=15000)
        expect(page.locator(f"#reject-drawer-{job_id}")).to_be_visible()
        expect(page.locator("#add-url")).to_be_visible()


def test_rejected_job_cannot_be_rejected_again(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    client.post(f"/jobs/{job_id}/reject")
    page = client.get("/?status=rejected").text
    assert f"job-card-{job_id}" in page
    assert f"/jobs/{job_id}/reject" not in page
    client.post(f"/jobs/{job_id}/reject")
    conn = get_connection(settings.db_path)
    try:
        assert len(list_recent_rejections(conn)) == 1
    finally:
        conn.close()
