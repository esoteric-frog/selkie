"""An email only suggests a stage. The status changes when the user clicks."""

from __future__ import annotations

from pathlib import Path

import pytest

from selkie.db import get_connection, init_db
from selkie.models import JobStatus
from selkie.services.gmail import ingest_email_message
from test_tester_findings import _add_job, _set_status, _status
from test_web_app import _make_client

_INVITE = "We would like to schedule an interview with you."
_REJECT = "We are not moving forward with your application."


def _mail(db: Path, snippet: str, message_id: str = "m1") -> int:
    conn = get_connection(db)
    try:
        record = ingest_email_message(
            conn,
            {
                "id": message_id,
                "gmail_thread_id": "t1",
                "sender": "Acme <hr@acme.com>",
                "subject": "Your Acme application",
                "snippet": snippet,
            },
        )
        return record.id
    finally:
        conn.close()


def _setup(tmp_path: Path, status: JobStatus = JobStatus.APPLIED):
    client, settings = _make_client(tmp_path)
    return client, settings.db_path, _add_job(settings.db_path, status=status)


@pytest.mark.parametrize(
    ("snippet", "target"), [(_INVITE, JobStatus.INTERVIEWING), (_REJECT, JobStatus.REJECTED)]
)
def test_email_suggests_and_the_click_applies(tmp_path: Path, snippet: str, target: JobStatus) -> None:
    client, db, job_id = _setup(tmp_path)
    thread_id = _mail(db, snippet)

    assert _status(db, job_id) == JobStatus.APPLIED
    page = client.get("/inbox").text
    assert f'action="/jobs/{job_id}/status"' in page
    assert f'name="status" value="{target}"' in page
    assert f'action="/inbox/{thread_id}/dismiss"' in page

    response = client.post(f"/jobs/{job_id}/status", data={"status": str(target), "thread_id": thread_id})
    assert response.url.path == "/inbox"
    assert _status(db, job_id) == target

    _set_status(db, job_id, JobStatus.APPLIED)
    assert 'name="status"' not in client.get("/inbox").text


def test_dismiss_keeps_status_until_a_new_message(tmp_path: Path) -> None:
    client, db, job_id = _setup(tmp_path)
    thread_id = _mail(db, _INVITE)

    assert client.post(f"/inbox/{thread_id}/dismiss").status_code == 200
    _mail(db, _INVITE)
    assert 'name="status"' not in client.get("/inbox").text
    assert _status(db, job_id) == JobStatus.APPLIED

    _mail(db, _INVITE, "m2")
    assert 'name="status" value="interviewing"' in client.get("/inbox").text


@pytest.mark.parametrize(
    ("status", "snippet"),
    [
        (JobStatus.QUEUED, _REJECT),
        (JobStatus.OFFER, _INVITE),
        (JobStatus.ARCHIVED, _INVITE),
        (JobStatus.INTERVIEWING, _INVITE),
        (JobStatus.APPLIED, "Thank you for applying."),
    ],
)
def test_no_suggestion_when_the_move_makes_no_sense(tmp_path: Path, status: JobStatus, snippet: str) -> None:
    client, db, job_id = _setup(tmp_path, status)
    _mail(db, snippet)

    assert 'name="status"' not in client.get("/inbox").text
    assert _status(db, job_id) == status


def test_stale_button_does_not_move_the_job(tmp_path: Path) -> None:
    client, db, job_id = _setup(tmp_path)
    thread_id = _mail(db, _INVITE)
    _set_status(db, job_id, JobStatus.OFFER)

    client.post(f"/jobs/{job_id}/status", data={"status": "interviewing", "thread_id": thread_id})
    assert _status(db, job_id) == JobStatus.OFFER


def test_mail_from_before_the_upgrade_suggests_nothing(tmp_path: Path) -> None:
    client, db, _ = _setup(tmp_path)
    _mail(db, _INVITE)
    conn = get_connection(db)
    try:
        with conn:
            conn.execute("ALTER TABLE gmail_threads DROP COLUMN suggestion_closed")
    finally:
        conn.close()

    init_db(db)
    assert 'name="status"' not in client.get("/inbox").text
