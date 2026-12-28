"""Behavior tests for the tester report: assisted fill, inbox, review, submit gate, and job pages."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from selkie.db import (
    get_connection,
    get_job,
    update_job_status,
    update_master_profile,
    upsert_job,
)
from selkie.models import JobRecord, JobStatus
from selkie.services.applier import run_assisted_fill
from selkie.services.gmail import ingest_email_message, list_gmail_threads, mark_thread_read, suggested_status
from test_resume_and_applier import _FormCaptureServer, _sample_profile
from test_web_app import _make_client

_REPORT = "<script>function r(n,v){navigator.sendBeacon('/capture',JSON.stringify({field:n,value:v}))}</script>"
_ANSWERS = [
    {"question": "Why are you interested in this role?", "answer": "WHY-ANSWER"},
    {"question": "What makes you a strong fit for this role?", "answer": "FIT-ANSWER"},
]


def _fill(body: str, pdf: Path | None = None) -> tuple[list[str], dict[str, str]]:
    server = _FormCaptureServer()
    server.routes["/apply"] = f"<!doctype html>{_REPORT}<form>{body}</form>"
    server.start()
    try:
        result = run_assisted_fill(
            url=server.url("/apply"),
            profile=_sample_profile(),
            resume_pdf_path=pdf,
            answers=_ANSWERS,
            headless=True,
            keep_open_seconds=0.3,
        )
    finally:
        server.stop()
    assert result.status == "paused_for_review", result.message
    return result.filled_fields, server.captured_fields


def _add_job(db_path: Path, **fields: object) -> int:
    conn = get_connection(db_path)
    try:
        values: dict[str, object] = {"external_id": "t:1", "title": "Clerk", "company": "Acme", **fields}
        job = upsert_job(conn, JobRecord(**values))  # type: ignore[arg-type]
        assert job.id is not None
        return job.id
    finally:
        conn.close()


def _status(db_path: Path, job_id: int) -> JobStatus:
    conn = get_connection(db_path)
    try:
        job = get_job(conn, job_id)
        assert job is not None
        return JobStatus(job.status)
    finally:
        conn.close()


def _suggestions(db_path: Path) -> list[JobStatus]:
    """Return every stage the inbox currently offers to apply."""
    conn = get_connection(db_path)
    try:
        found = [
            suggested_status(thread, get_job(conn, thread.job_id))
            for thread in list_gmail_threads(conn)
            if thread.job_id is not None
        ]
    finally:
        conn.close()
    return [status for status in found if status is not None]


def _set_status(db_path: Path, job_id: int, status: JobStatus) -> None:
    conn = get_connection(db_path)
    try:
        update_job_status(conn, job_id, status)
    finally:
        conn.close()


def _profile(db_path: Path, **changes: object) -> None:
    conn = get_connection(db_path)
    try:
        update_master_profile(conn, _sample_profile().model_copy(update=changes))
    finally:
        conn.close()


@contextmanager
def _live(app: object) -> Iterator[str]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))  # type: ignore[arg-type]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(5)


# 1
def test_fill_leaves_other_peoples_boxes_empty() -> None:
    labels = {
        "a": "Reference name",
        "b": "Reference phone",
        "c": "Reference email",
        "d": "Emergency contact phone",
        "e": "School name",
        "f": "Manager's name",
        "mine": "Your name",
    }
    body = "".join(f'<label for="{i}">{text}</label><input id="{i}" name="{i}">' for i, text in labels.items())
    filled, _ = _fill(body)
    assert filled == ["mine"]


# 2
def test_fill_skips_legal_questions_and_answers_why() -> None:
    questions = {
        "work": "Are you legally authorized to work in the United States?",
        "felony": "Have you ever been convicted of a felony? If yes, explain why.",
        "why": "Why are you interested in this role?",
    }
    body = "".join(
        f'<label for="{i}">{q}</label><textarea id="{i}" name="{i}" oninput="r(\'{i}\',this.value)"></textarea>'
        for i, q in questions.items()
    )
    body += '<label for="loc">Are you authorized to work in this location?</label><input id="loc" name="loc">'
    filled, values = _fill(body)
    assert filled == ["why"]
    assert values == {"why": "WHY-ANSWER"}


# 6 and 17
def test_fill_keeps_resume_out_of_cover_letter_and_names_the_file(tmp_path: Path) -> None:
    pdf = tmp_path / "job-1.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    slot = '<label for="{0}">{1}</label><input type="file" id="{0}" name="{0}" onchange="r(\'{0}\',this.files[0].name)">'
    filled, _ = _fill(slot.format("cover_letter", "Cover letter"), pdf)
    assert filled == []
    filled, values = _fill(slot.format("cover_letter", "Cover letter") + slot.format("resume", "Resume"), pdf)
    assert filled == ["resume"]
    assert values == {"resume": "Clara-Vance-Resume.pdf"}


# 3
@pytest.mark.parametrize(
    "snippet",
    [
        "We received your application. If your background fits, we will reach out to schedule an interview.",
        "We received your application. Unfortunately we cannot reply to every applicant.",
    ],
)
def test_receipt_email_keeps_job_applied(tmp_path: Path, snippet: str) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    conn = get_connection(settings.db_path)
    record = ingest_email_message(
        conn, {"threadId": "t", "subject": "Acme application", "snippet": snippet, "sender": "hr@acme.com"}
    )
    conn.close()
    assert record.job_id == job_id
    assert record.classification == "received"
    assert _suggestions(settings.db_path) == []


# 18
def test_reading_the_same_email_again_keeps_it_read(tmp_path: Path) -> None:
    _, settings = _make_client(tmp_path)
    conn = get_connection(settings.db_path)
    old = {"id": "m1", "threadId": "t", "labelIds": ["UNREAD"], "internalDate": "1000000"}
    record = ingest_email_message(conn, old)
    assert record.id is not None
    mark_thread_read(conn, record.id)
    assert ingest_email_message(conn, old).unread is False

    new = {"id": "m2", "threadId": "t", "labelIds": ["UNREAD"], "internalDate": "2000000"}
    assert ingest_email_message(conn, new).unread is True
    mark_thread_read(conn, record.id)
    for message in (new, old, new):
        ingest_email_message(conn, message)
    assert [t.unread for t in list_gmail_threads(conn)] == [False]
    conn.close()


# 11
def test_inbox_offers_connect_when_token_is_expired(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.gmail_credentials_path.write_text("{}", encoding="utf-8")
    settings.gmail_token_path.write_text(
        '{"token":"x","client_id":"a","client_secret":"b","refresh_token":"","expiry":"2001-01-01T00:00:00Z"}',
        encoding="utf-8",
    )
    page = client.get("/inbox").text
    assert "Connect Gmail</button>" in page
    assert ">Connected</span>" not in page


# 12
@pytest.mark.parametrize("path", ["/inbox/sync", "/inbox/1/draft-reply"])
def test_gmail_network_failure_shows_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    client, settings = _make_client(tmp_path)
    conn = get_connection(settings.db_path)
    ingest_email_message(conn, {"threadId": "t", "sender": "hr@acme.com"})
    conn.close()

    class _Creds:
        valid = True

    def _down(*args: object, **kwargs: object) -> None:
        raise OSError("network down")

    monkeypatch.setattr("selkie.services.gmail._load_gmail_credentials", lambda settings: _Creds())
    monkeypatch.setattr("selkie.services.gmail.build", _down)
    response = client.post(path)
    assert response.status_code == 200
    assert "network down" in response.text


# 4
def test_enter_acts_on_the_focused_card(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    ids = [
        _add_job(settings.db_path, external_id=f"t:{n}", status=JobStatus.DRAFTING, ai_fit_score=score)
        for n, score in ((1, 9), (2, 5))
    ]
    with _live(client.app) as base, sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        context.add_cookies([{"name": "selkie_skip_welcome", "value": "1", "url": base}])
        page = context.new_page()
        page.goto(f"{base}/review")
        page.click(f'#review-card-{ids[0]} [data-enjoy-value="7"]')
        page.focus(f"#review-card-{ids[1]} form.quick-no-form button")
        with page.expect_navigation():
            page.keyboard.press("Enter")
        browser.close()
    assert _status(settings.db_path, ids[1]) == JobStatus.REJECTED
    assert _status(settings.db_path, ids[0]) == JobStatus.DRAFTING


# 5
def test_rank_tooltip_shows_job_title_as_text(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    title = 'Clerk <img src=x onerror="window.PWNED=1">'
    _add_job(settings.db_path, title=title, status=JobStatus.READY_TO_SUBMIT, hourly_min=20, drive_minutes=20)
    with _live(client.app) as base, sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        context.add_cookies([{"name": "selkie_skip_welcome", "value": "1", "url": base}])
        page = context.new_page()
        page.goto(f"{base}/rank")
        page.hover(".rank-dot-group")
        page.wait_for_timeout(300)
        assert title in page.inner_text("#rank-tooltip")
        assert page.evaluate("window.PWNED") is None
        browser.close()


# 14
def test_job_page_shows_the_saved_score(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    client.post(
        f"/jobs/{job_id}/scores",
        data={
            "phase": "pre",
            "take_home_pay": "9.2",
            "enjoyability": "9",
            "travel_distance": "9",
            "privacy_odds": "9",
            "networking": "9",
        },
    )
    with _live(client.app) as base, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base}/jobs/{job_id}")
        assert page.inner_text("#weighted-readout-pre").strip() == "9.04"
        browser.close()


# 15
def test_job_in_review_shows_its_stage_and_move_keeps_it(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    assert '<option value="drafting" selected>' in client.get(f"/jobs/{job_id}").text
    assert client.post(f"/jobs/{job_id}/status", data={"status": "drafting"}).status_code == 200
    assert _status(settings.db_path, job_id) == JobStatus.DRAFTING


# 13
def test_typed_pay_estimate_gives_monthly_pay(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING, hours_per_week_min=20, hours_per_week_max=20)
    client.post(f"/jobs/{job_id}/approve", data={"enjoyability": "7", "hourly_estimate": "25"})
    conn = get_connection(settings.db_path)
    job = get_job(conn, job_id)
    conn.close()
    assert job is not None
    assert job.monthly_net_min == job.monthly_net_max
    assert job.monthly_net_min == pytest.approx(25 * 20 * 4.33 * 0.85, rel=0.01)


# 16
def test_approve_again_keeps_job_applied(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _profile(settings.db_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    client.post(f"/jobs/{job_id}/approve")
    _set_status(settings.db_path, job_id, JobStatus.APPLIED)
    client.post(f"/jobs/{job_id}/approve")
    assert _status(settings.db_path, job_id) == JobStatus.APPLIED


# 7
def test_uploaded_resume_hides_generated_resume_tools(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _profile(settings.db_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "uploaded_resume.pdf").write_bytes(b"%PDF-1.4\n")
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    client.post(f"/jobs/{job_id}/approve")
    page = client.get("/submit").text
    for tool in ("Fact-check diff", "Make again", "Hand-edited", "Edit resume"):
        assert tool not in page


# 8
def test_make_again_warns_and_stays_on_submit_gate(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _profile(settings.db_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    client.post(f"/jobs/{job_id}/approve")
    with _live(client.app) as base, sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        context.add_cookies([{"name": "selkie_skip_welcome", "value": "1", "url": base}])
        page = context.new_page()
        page.goto(f"{base}/submit")
        messages: list[str] = []
        page.once("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        page.click("text=Make again")
        assert messages and "edits" in messages[0]
        page.once("dialog", lambda d: d.accept())
        with page.expect_navigation():
            page.click("text=Make again")
        assert page.url.split("?")[0] == f"{base}/submit"
        browser.close()


# 9
@pytest.mark.parametrize(
    ("start", "end", "reason"),
    [
        ("2024-05", "2023-01", "after the end date"),
        ("2024-13", "", "not a real date"),
        ("2999-01", "", "in the future"),
    ],
)
def test_bad_profile_dates_say_what_is_wrong(tmp_path: Path, start: str, end: str, reason: str) -> None:
    client, settings = _make_client(tmp_path)
    exp = _sample_profile().experience[0].model_copy(update={"start_date": start, "end_date": end})
    _profile(settings.db_path, experience=[exp])
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    page = client.post(f"/jobs/{job_id}/approve").text
    assert reason in page
    assert "Cataloging Assistant" in page
    assert start in page


# 10
def test_bad_resume_edit_keeps_text_and_shows_reason(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _profile(settings.db_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    client.post(f"/jobs/{job_id}/approve")
    page = client.post(f"/jobs/{job_id}/resume/edit", data={"rendercv_yaml": "name: [oops"}).text
    assert "name: [oops</textarea>" in page
    assert "line 1" in page
    bad_schema = "cv:\n  name: A\n  email: not-an-email\n"
    page = client.post(f"/jobs/{job_id}/resume/edit", data={"rendercv_yaml": bad_schema}).text
    assert "not-an-email</textarea>" in page.replace("\n</textarea>", "</textarea>")
    assert "cv.email" in page
