"""Behavior tests for the apply tester report: resume upload, inbox, assisted fill, submit gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from selkie.db import get_connection, update_master_profile
from selkie.models import JobStatus
from selkie.services.applier import run_assisted_fill
from selkie.services.gmail import ingest_email_message
from selkie.services.resume import generate_resume_draft, save_edited_resume_draft
from selkie.llm.client import LLMClient
from selkie.config import Settings
from test_resume_and_applier import _FormCaptureServer, _sample_profile
from test_tester_findings import _REPORT, _add_job, _set_status, _status, _suggestions
from test_web_app import _make_client

_ANSWERS = [
    {"question": "Why are you interested in this role?", "answer": "WHY-ANSWER"},
    {"question": "What is your availability?", "answer": "HOURS-ANSWER"},
]


def _fill(body: str, location: str = "Springfield, OR") -> dict[str, str]:
    profile = _sample_profile()
    profile.location = location
    server = _FormCaptureServer()
    server.routes["/apply"] = f"<!doctype html>{_REPORT}<form>{body}</form>"
    server.start()
    try:
        result = run_assisted_fill(
            url=server.url("/apply"),
            profile=profile,
            resume_pdf_path=None,
            answers=_ANSWERS,
            headless=True,
            keep_open_seconds=0.3,
        )
    finally:
        server.stop()
    assert result.status == "paused_for_review", result.message
    return server.captured_fields


def _box(label: str, key: str, tag: str = "input", extra: str = "") -> str:
    close = "</textarea>" if tag == "textarea" else ""
    return f'<label>{label} <{tag} name="{key}" {extra} oninput="r(\'{key}\', this.value)">{close}</label><br>'


def _draft(db: Path, data_dir: Path, job_id: int) -> None:
    conn = get_connection(db)
    try:
        update_master_profile(conn, _sample_profile())
        generate_resume_draft(
            conn, job_id, LLMClient(Settings(_env_file=None, llm_provider="anthropic")), data_dir / "resumes"
        )
    finally:
        conn.close()


def _upload(client, body: bytes):  # type: ignore[no-untyped-def]
    return client.post("/profile/resume-pdf", files={"resume": ("r.pdf", body)})


def _pdf(word: str) -> bytes:
    return f"%PDF-1.4\n1 0 obj\n<< /Title ({word}) >>\nendobj\n%%EOF\n".encode()


def test_new_resume_upload_replaces_the_one_on_a_waiting_job(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _upload(client, _pdf("OLD"))
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    _upload(client, _pdf("NEW"))
    client.get("/submit")
    assert client.get(f"/files/resumes/job-{job_id}.pdf").content == _pdf("NEW")


def test_text_file_with_pdf_header_is_rejected(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _upload(client, b"%PDF- this is only a text file\n")
    assert not (settings.data_dir / "uploaded_resume.pdf").exists()


@pytest.mark.parametrize(
    "snippet",
    [
        "Unfortunately the 2pm slot is taken. Can you do 3pm for your interview?",
        "Unfortunately we must reschedule your interview.",
    ],
)
def test_new_interview_time_is_not_a_rejection(tmp_path: Path, snippet: str) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    _ingest(settings.db_path, snippet)
    assert _suggestions(settings.db_path) == [JobStatus.INTERVIEWING]


@pytest.mark.parametrize(
    "snippet",
    [
        "We receive many applications; only those selected for an interview will be contacted.",
        "Only shortlisted candidates will be invited to interview.",
    ],
)
def test_only_selected_get_interview_keeps_job_applied(tmp_path: Path, snippet: str) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    _ingest(settings.db_path, snippet)
    assert _suggestions(settings.db_path) == []


def _ingest(db: Path, snippet: str) -> None:
    conn = get_connection(db)
    try:
        ingest_email_message(
            conn,
            {"gmail_thread_id": "g1", "sender": "Acme <hr@acme.com>", "subject": "Acme", "snippet": snippet},
        )
    finally:
        conn.close()


def test_fill_leaves_other_name_and_phone_boxes_empty() -> None:
    boxes = {
        "middle": "Middle name", "preferred": "Preferred name", "say": "Pronounce your name",
        "pet": "Pet's name", "ext": "Phone extension", "code": "Phone country code",
    }
    got = _fill(
        _box("Full name", "full_name") + _box("Phone", "phone")
        + "".join(_box(label, key) for key, label in boxes.items())
    )
    assert got == {"full_name": _sample_profile().full_name, "phone": _sample_profile().phone}


def test_fill_skips_a_locked_box_and_fills_the_rest() -> None:
    got = _fill(
        _box("Full name", "full_name", extra="readonly")
        + _box("Why are you interested?", "why", tag="textarea", extra="readonly")
        + _box("Email", "email")
    )
    assert got == {"email": _sample_profile().email}


def test_fill_ignores_unrelated_why_and_hours_questions() -> None:
    got = _fill(
        _box("Why did you leave your last job?", "left", tag="textarea")
        + _box("How many hours of sleep do you get?", "sleep", tag="textarea")
        + _box("Why do you want this role?", "why", tag="textarea")
        + _box("How many hours a week can you work?", "hours", tag="textarea")
    )
    assert got == {"why": "WHY-ANSWER", "hours": "HOURS-ANSWER"}


def test_fill_puts_each_part_of_the_address_in_its_box() -> None:
    got = _fill(
        _box("Street address", "street") + _box("Zip", "zip") + _box("State", "state")
        + _box("City", "city") + _box("Location", "location")
    )
    assert got == {"state": "OR", "city": "Springfield", "location": "Springfield, OR"}


def test_screen_shows_the_reply_that_was_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    monkeypatch.setattr(
        "selkie.routes.inbox.create_gmail_draft_reply",
        lambda *a, **k: {"connected": True, "subject": "Re: Hi", "body": "AI-WRITTEN-BODY"},
    )
    _ingest(settings.db_path, "Hello there")
    page = client.post("/inbox/1/draft-reply")
    assert "AI-WRITTEN-BODY" in page.text


def test_make_again_after_an_edit_drops_the_hand_edited_label(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    conn = get_connection(settings.db_path)
    try:
        yaml_text = conn.execute("SELECT rendercv_yaml FROM resume_drafts").fetchone()[0]
        save_edited_resume_draft(
            conn, job_id, yaml_text.replace("name:", "name: Edited", 1), settings.data_dir / "resumes"
        )
    finally:
        conn.close()
    assert "Hand-edited" in client.get("/submit").text
    _draft(settings.db_path, settings.data_dir, job_id)
    assert "Hand-edited" not in client.get("/submit").text


def test_emptied_answer_keeps_its_question(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    client.post(f"/jobs/{job_id}/answers/edit", data={"questions": ["KEEP-ME?"], "answers": [""]})
    assert "KEEP-ME?" in client.get("/submit").text


@pytest.mark.parametrize("stage", [JobStatus.OFFER, JobStatus.INTERVIEWING, JobStatus.REJECTED])
def test_old_mark_applied_button_keeps_the_later_stage(tmp_path: Path, stage: JobStatus) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    _set_status(settings.db_path, job_id, stage)
    client.post(f"/jobs/{job_id}/mark-applied")
    assert _status(settings.db_path, job_id) == stage


def test_notes_first_still_offers_to_generate_prep(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    client.post(f"/jobs/{job_id}/interview-notes", data={"user_notes": "hi"})
    page = client.get(f"/jobs/{job_id}").text
    assert "Regenerate questions" not in page
    assert "4 role-specific questions</h3>" not in page
