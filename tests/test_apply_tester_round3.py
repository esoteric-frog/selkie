"""Behavior tests for the third apply tester report."""

from __future__ import annotations

from pathlib import Path

import pytest

from selkie.db import get_connection
from selkie.models import JobStatus, MasterProfile
from selkie.services import applier
from selkie.services.gmail import classify_email, ingest_email_message
from selkie.services.resume import build_rendercv_yaml, compile_rendercv_pdf
from test_apply_report_findings import _box, _draft, _fill, _pdf, _upload
from test_resume_and_applier import _sample_profile
from test_tester_findings import _add_job, _suggestions
from test_web_app import _make_client

_INVITE = "We would like to schedule an interview with you."
_REJECT = "We are not moving forward with your application."


def _mail(db: Path, snippet: str, day: int, thread: str = "t1") -> None:
    conn = get_connection(db)
    try:
        ingest_email_message(
            conn,
            {
                "id": f"m{day}",
                "gmail_thread_id": thread,
                "sender": "Acme <hr@acme.com>",
                "subject": "Acme",
                "snippet": snippet,
                "received_at": f"2026-12-{day:02d}T12:00:00+00:00",
            },
        )
    finally:
        conn.close()


def test_newer_thank_you_does_not_hide_an_invite(tmp_path: Path) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    _mail(settings.db_path, "Thank you for applying.", 10)
    _mail(settings.db_path, _INVITE, 1, "t2")
    assert _suggestions(settings.db_path) == [JobStatus.INTERVIEWING]


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("Thanks for applying! Here are some interview tips.", "received"),
        (
            "We received your application. Our team will review it and contact you about an interview.",
            "received",
        ),
        ("We went with another candidate after your interview.", "rejection"),
        ("We have chosen to pursue other applicants.", "rejection"),
        ("Thank you for applying. We would like to interview you.", "interview_invite"),
    ],
)
def test_email_kind(snippet: str, expected: str) -> None:
    assert classify_email("Acme", snippet, "hr@acme.com") == expected


def test_removed_upload_is_not_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    _upload(client, _pdf("MINE"))
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    client.post("/profile/resume-pdf/delete")
    assert _attached(client, settings, job_id, monkeypatch) is None
    assert f"job-{job_id}.pdf" not in client.get("/submit").text


def test_upload_replaces_an_already_built_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    built = (settings.data_dir / "resumes" / f"job-{job_id}.pdf").read_bytes()
    _upload(client, _pdf("MINE"))
    assert _attached(client, settings, job_id, monkeypatch) == _pdf("MINE")
    assert f"job-{job_id}-upload.pdf" in client.get("/submit").text
    client.post("/profile/resume-pdf/delete")
    assert _attached(client, settings, job_id, monkeypatch) == built


def _attached(client, settings, job_id: int, monkeypatch: pytest.MonkeyPatch) -> bytes | None:  # type: ignore[no-untyped-def]
    """Press assisted fill and return the file the browser would get."""
    sent: list[bytes | None] = []

    def _fake_fill(*, url: str, resume_pdf_path: Path | None, **_: object) -> applier.AssistedApplyResult:
        sent.append(resume_pdf_path.read_bytes() if resume_pdf_path else None)
        return applier.AssistedApplyResult(status="paused_for_review", url=url, message="ok")

    class _Now:
        def __init__(self, target, daemon: bool) -> None:  # type: ignore[no-untyped-def]
            self.start = target

    monkeypatch.setattr("selkie.routes.submit.run_assisted_fill", _fake_fill)
    monkeypatch.setattr("selkie.routes.submit.threading.Thread", _Now)
    conn = get_connection(settings.db_path)
    with conn:
        conn.execute("UPDATE jobs SET url = 'https://example.com/apply' WHERE id = ?", (job_id,))
    conn.close()
    client.post(f"/jobs/{job_id}/assisted-fill", follow_redirects=False)
    return sent[0]


def test_quote_in_name_still_builds_the_pdf(tmp_path: Path) -> None:
    profile = MasterProfile(full_name='Jane "JJ" Doe', location='The "Flats", OR')
    pdf, _ = compile_rendercv_pdf(build_rendercv_yaml(profile, {}), tmp_path, "r")
    assert pdf.is_file()


def test_fill_leaves_boxes_that_are_not_your_name_empty() -> None:
    boxes = {
        "sig": "Type your name as your electronic signature",
        "org": "Name of current organization",
        "src": "Name of website or person",
        "want": "Desired position name",
        "job": "Name of the job you are applying for",
    }
    got = _fill(
        _box("Full name", "job_application_full_name")
        + "".join(_box(label, key) for key, label in boxes.items())
    )
    assert got == {"job_application_full_name": _sample_profile().full_name}


def test_empty_resume_edit_stays_on_submit_gate(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.DRAFTING)
    _draft(settings.db_path, settings.data_dir, job_id)
    page = client.post(f"/jobs/{job_id}/resume/edit", data={"rendercv_yaml": ""})
    assert page.status_code == 200
    assert "Resume text is empty" in page.text
    assert "cv:" in page.text
