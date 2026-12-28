"""Behavior tests for the fourth apply tester report."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from selkie.config import Settings
from selkie.db import get_connection, update_master_profile
from selkie.llm.client import LLMClient
from selkie.models import JobStatus, MasterProfile, ExperienceItem
from selkie.services.gmail import classify_email, ingest_email_message
from selkie.services.resume import build_rendercv_yaml, compile_rendercv_pdf, generate_resume_draft
from test_apply_report_findings import _fill
from test_apply_tester_round3 import _box
from test_tester_findings import _add_job, _status, _suggestions
from test_web_app import _make_client


def test_fill_keeps_the_state_out_of_questions() -> None:
    body = "".join(
        _box(label, key)
        for key, label in {
            "salary": "Desired salary (please state)",
            "rate": "Expected hourly rate (please state)",
            "hear": "How did you hear about us? Please state",
            "move": "Willing to relocate to this location? (Yes/No)",
            "live": "Do you currently live in this state?",
            "state": "State (please state)",
            "city": "What city do you live in?",
            "where": "Current location",
        }.items()
    )
    assert _fill(body, "Austin, TX") == {"state": "TX", "city": "Austin", "where": "Austin, TX"}


@pytest.mark.parametrize("profile", [MasterProfile(), MasterProfile(full_name="Jane Doe")])
def test_empty_profile_makes_no_resume(tmp_path: Path, profile: MasterProfile) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    conn = get_connection(settings.db_path)
    try:
        update_master_profile(conn, profile)
        client = LLMClient(Settings(_env_file=None, llm_provider="anthropic"))
        with pytest.raises(ValueError, match="(?i)fill in your.*profile"):
            generate_resume_draft(conn, job_id, client, settings.data_dir / "resumes")
    finally:
        conn.close()
    assert _status(settings.db_path, job_id) != JobStatus.READY_TO_SUBMIT


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("We received your application. Here is what to expect from our interview process.", "received"),
        ("Thanks for applying. Our interview process has three stages.", "received"),
        ("We would like to start the interview process with you.", "interview_invite"),
        ("We have moved forward with other applicants.", "rejection"),
        ("We will not be proceeding with your application.", "rejection"),
    ],
)
def test_email_kind(snippet: str, expected: str) -> None:
    assert classify_email("Acme", snippet, "hr@acme.com") == expected


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("Our target start date is soon. Schedule a time for your interview.", JobStatus.APPLIED),
        ("Target would like to schedule a time for your interview.", JobStatus.INTERVIEWING),
    ],
)
def test_common_word_is_not_a_company(tmp_path: Path, snippet: str, expected: JobStatus) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    conn = get_connection(settings.db_path)
    try:
        with conn:
            conn.execute("UPDATE jobs SET company = 'Target', company_domain = '' WHERE id = ?", (job_id,))
        ingest_email_message(
            conn,
            {
                "id": "m1",
                "gmail_thread_id": "t1",
                "sender": "bob@othercorp.com",
                "subject": "Hello",
                "snippet": snippet,
                "received_at": "2026-12-01T12:00:00+00:00",
            },
        )
    finally:
        conn.close()
    assert _suggestions(settings.db_path) == ([] if expected == JobStatus.APPLIED else [expected])


@pytest.mark.parametrize(("start", "end"), [("2024-05", "2024"), ("2024", "2024-05"), ("2024-05-20", "2024-05")])
def test_dates_in_the_same_year_build_the_pdf(tmp_path: Path, start: str, end: str) -> None:
    job = ExperienceItem(title="Clerk", company="Acme", start_date=start, end_date=end)
    profile = MasterProfile(full_name="Jane Doe", experience=[job])
    pdf, _ = compile_rendercv_pdf(build_rendercv_yaml(profile, {}), tmp_path, "r")
    assert pdf.is_file()


def test_enjoy_label_stays_on_one_line(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _add_job(settings.db_path, status=JobStatus.READY_TO_SUBMIT)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(client.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.02)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.context.add_cookies(
                [{"name": "selkie_skip_welcome", "value": "1", "url": f"http://127.0.0.1:{port}"}]
            )
            page.goto(f"http://127.0.0.1:{port}/rank")
            lines = page.locator(".rank-enjoy-inline label").first.evaluate(
                "el => { const r = document.createRange(); r.selectNodeContents(el);"
                " return r.getClientRects().length; }"
            )
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    assert lines == 1
