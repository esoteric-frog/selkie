"""Tests for Phase 4 (Gmail OAuth funnel) and Phase 5 (Interview prep + weighted scoring)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.db import get_connection, get_job, init_db, upsert_job
from selkie.llm import LLMClient
from selkie.main import create_app
from selkie.models import JobRecord, JobScoreInput, JobStatus, ScoreWeights
from selkie.services.gmail import (
    GMAIL_SCOPES,
    classify_email,
    create_gmail_draft_reply,
    ingest_email_message,
    list_gmail_threads,
    mark_thread_read,
    match_email_to_job,
    suggested_status,
    sync_gmail_inbox,
)
from selkie.services.interview import (
    CORE_INTERVIEW_QUESTIONS,
    generate_interview_prep,
    get_interview_prep,
    save_interview_notes,
)
from selkie.services.scoring import (
    compute_weighted_score,
    convert_raw_sighting_odds_to_privacy_score,
    get_comparison_board,
    get_job_scores,
    upsert_job_score,
)


def _open_db(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)
    return get_connection(db_path)


def test_gmail_scopes_never_include_send() -> None:
    assert GMAIL_SCOPES == [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
    ]
    assert all("gmail.send" not in scope for scope in GMAIL_SCOPES)


def test_classify_email_distinguishes_all_categories() -> None:
    assert (
        classify_email(
            subject="Interview Invitation: Library Assistant",
            snippet="We would love to schedule a call. Share your availability to chat this week.",
            sender="hiring@oakridge.org",
        )
        == "interview_invite"
    )
    assert (
        classify_email(
            subject="Thank you for applying to Maple Books",
            snippet="We appreciate your interest, however we are moving forward with other candidates.",
            sender="no-reply@greenhouse.io",
        )
        == "rejection"
    )
    assert (
        classify_email(
            subject="Next steps for your Archive Clerk application",
            snippet="Please complete this short assessment and confirm additional information.",
            sender="jobs@museum.org",
        )
        == "follow_up"
    )
    assert (
        classify_email(
            subject="Application received",
            snippet="Thank you for applying to Bright Studio. Your application has been received.",
            sender="no-reply@lever.co",
        )
        == "received"
    )
    assert (
        classify_email(
            subject="Weekend farmers market flyer",
            snippet="Fresh bread and local honey on Saturday morning.",
            sender="news@market.local",
        )
        == "other"
    )


def test_classify_email_uses_llm_when_configured() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"classification": "follow_up"})}}
                ]
            },
        )

    settings = Settings(llm_provider="openai", openai_api_key="test-key")
    client = LLMClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    result = classify_email(
        subject="Quick update",
        snippet="Checking in on your portfolio link",
        sender="studio@example.com",
        llm_client=client,
    )
    assert result == "follow_up"


def test_match_ats_email_and_ingest_suggests_a_stage(tmp_path: Path) -> None:
    conn = _open_db(tmp_path)
    try:
        other_job = upsert_job(
            conn,
            JobRecord(
                external_id="gh:1",
                title="Gift Shop Associate",
                company="Metro Aquarium",
                company_domain="metroaquarium.org",
                status=JobStatus.APPLIED,
            ),
        )
        target_job = upsert_job(
            conn,
            JobRecord(
                external_id="gh:2",
                title="Archive Assistant",
                company="Oakridge Museum",
                company_domain="oakridgemuseum.org",
                status=JobStatus.APPLIED,
            ),
        )
        queued_job = upsert_job(
            conn,
            JobRecord(
                external_id="gh:3",
                title="Bookstore Clerk",
                company="Riverbend Books",
                company_domain="riverbendbooks.com",
                status=JobStatus.QUEUED,
            ),
        )
        assert other_job.id is not None
        assert target_job.id is not None
        assert queued_job.id is not None

        matched_id = match_email_to_job(
            conn,
            sender="Greenhouse <no-reply@greenhouse.io>",
            subject="Interview invitation with Oakridge Museum",
            snippet="We would like to invite you to interview for the Archive Assistant role.",
        )
        assert matched_id == target_job.id

        no_match = match_email_to_job(
            conn,
            sender="newsletter@coffeeplace.com",
            subject="Spring roast is here",
            snippet="Stop by for a free sample.",
        )
        assert no_match is None

        thread = ingest_email_message(
            conn,
            {
                "gmail_thread_id": "thr-101",
                "gmail_message_id": "msg-101",
                "sender": "Greenhouse <no-reply@greenhouse.io>",
                "subject": "Interview invitation with Oakridge Museum",
                "snippet": "We would like to schedule a call for Archive Assistant.",
                "received_at": "2026-12-10T18:00:00Z",
                "unread": True,
            },
        )
        assert thread.job_id == target_job.id
        assert thread.classification == "interview_invite"
        assert thread.unread is True

        refreshed_target = get_job(conn, target_job.id)
        assert refreshed_target is not None
        assert refreshed_target.status == JobStatus.APPLIED
        assert suggested_status(thread, refreshed_target) == JobStatus.INTERVIEWING

        # A rejection for a queued job suggests nothing; for an applied job it suggests rejected.
        queued_thread = ingest_email_message(
            conn,
            {
                "gmail_thread_id": "thr-102",
                "gmail_message_id": "msg-102",
                "sender": "jobs@riverbendbooks.com",
                "subject": "Update from Riverbend Books",
                "snippet": "Unfortunately we decided not to proceed.",
            },
        )
        refreshed_queued = get_job(conn, queued_job.id)
        assert refreshed_queued is not None
        assert suggested_status(queued_thread, refreshed_queued) is None

        other_thread = ingest_email_message(
            conn,
            {
                "gmail_thread_id": "thr-103",
                "gmail_message_id": "msg-103",
                "sender": "hiring@metroaquarium.org",
                "subject": "Your application",
                "snippet": "Unfortunately, we are moving forward with other candidates.",
            },
        )
        refreshed_other = get_job(conn, other_job.id)
        assert refreshed_other is not None
        assert refreshed_other.status == JobStatus.APPLIED
        assert suggested_status(other_thread, refreshed_other) == JobStatus.REJECTED

        unread_threads = list_gmail_threads(conn, unread_only=True)
        assert len(unread_threads) == 3
        assert thread.id is not None
        mark_thread_read(conn, thread.id)
        unread_after = list_gmail_threads(conn, unread_only=True)
        assert len(unread_after) == 2
        assert all(item.id != thread.id for item in unread_after)
    finally:
        conn.close()


def test_sync_gmail_inbox_when_disconnected_and_connected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _open_db(tmp_path)
    try:
        job = upsert_job(
            conn,
            JobRecord(
                external_id="ind:1",
                title="Catalog Assistant",
                company="Cedar Library",
                company_domain="cedarlibrary.org",
                status=JobStatus.APPLIED,
            ),
        )
        assert job.id is not None

        missing_settings = Settings(gmail_token_path=tmp_path / "missing_token.json")
        disconnected = sync_gmail_inbox(conn, missing_settings)
        assert disconnected == {
            "connected": False,
            "synced": 0,
            "message": "Gmail not connected yet",
        }

        token_file = tmp_path / "gmail_token.json"
        token_file.write_text("{}", encoding="utf-8")
        connected_settings = Settings(gmail_token_path=token_file)

        fake_creds = MagicMock(valid=True, expired=False)
        monkeypatch.setattr(
            "selkie.services.gmail.Credentials.from_authorized_user_file",
            lambda path, scopes: fake_creds,
        )

        fake_service = MagicMock()
        fake_service.users().messages().list().execute.return_value = {
            "messages": [{"id": "m-1", "threadId": "t-1"}]
        }
        fake_service.users().messages().get().execute.return_value = {
            "id": "m-1",
            "threadId": "t-1",
            "snippet": "Can we schedule a call to discuss Catalog Assistant?",
            "labelIds": ["UNREAD"],
            "internalDate": "1765389600000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "HR <hr@cedarlibrary.org>"},
                    {"name": "Subject", "value": "Interview with Cedar Library"},
                ]
            },
        }
        fake_service.users().drafts().create().execute.return_value = {"id": "draft-999"}
        monkeypatch.setattr("selkie.services.gmail.build", lambda *args, **kwargs: fake_service)

        synced = sync_gmail_inbox(conn, connected_settings, max_results=10)
        assert synced["connected"] is True
        assert synced["synced"] == 1

        threads = list_gmail_threads(conn, job_id=job.id)
        assert len(threads) == 1
        assert threads[0].id is not None
        assert threads[0].classification == "interview_invite"

        draft_res = create_gmail_draft_reply(conn, threads[0].id, connected_settings)
        assert draft_res["connected"] is True
        assert draft_res["draft_id"] == "draft-999"
        assert "\u2014" not in draft_res["body"]

        updated_threads = list_gmail_threads(conn, job_id=job.id)
        assert updated_threads[0].draft_id == "draft-999"
    finally:
        conn.close()


def test_interview_prep_includes_all_8_core_questions_and_persists_notes(tmp_path: Path) -> None:
    conn = _open_db(tmp_path)
    try:
        assert len(CORE_INTERVIEW_QUESTIONS) == 8
        assert all("\u2014" not in q for q in CORE_INTERVIEW_QUESTIONS)

        job = upsert_job(
            conn,
            JobRecord(
                external_id="ind:prep-1",
                title="Archival Scanning Assistant",
                company="County Historical Society",
                missing_pay=True,
                missing_hours=True,
                description="Digitize historical manuscripts and maintain catalog records in a quiet reading room.",
            ),
        )
        assert job.id is not None
        assert get_interview_prep(conn, job.id) is None

        prep = generate_interview_prep(conn, job.id)
        assert prep.core_questions == CORE_INTERVIEW_QUESTIONS
        assert len(prep.core_questions) == 8
        assert len(prep.role_questions) == 4
        assert any("pay" in q.lower() or "hourly" in q.lower() for q in prep.role_questions)
        assert any("hours" in q.lower() for q in prep.role_questions)

        saved_notes = save_interview_notes(
            conn,
            job.id,
            "Spoke with supervisor Maya; flexible Tuesday/Thursday afternoon shifts.",
        )
        assert saved_notes.user_notes.startswith("Spoke with supervisor Maya")

        regenerated = generate_interview_prep(conn, job.id)
        assert regenerated.user_notes == saved_notes.user_notes
        assert len(regenerated.role_questions) == 4
    finally:
        conn.close()


def test_weighted_scoring_privacy_inversion_and_comparison_board(tmp_path: Path) -> None:
    assert convert_raw_sighting_odds_to_privacy_score(9) == 2.0
    assert convert_raw_sighting_odds_to_privacy_score(2) == 9.0

    weights = ScoreWeights(
        take_home_pay=0.40,
        enjoyability=0.25,
        travel_distance=0.15,
        privacy_odds=0.15,
        networking=0.05,
    )
    score_input = JobScoreInput(
        phase="pre",
        take_home_pay=9.0,
        enjoyability=8.0,
        travel_distance=6.0,
        privacy_odds=convert_raw_sighting_odds_to_privacy_score(2),  # 9.0
        networking=4.0,
    )
    # 9*0.4 + 8*0.25 + 6*0.15 + 9*0.15 + 4*0.05 = 3.6 + 2.0 + 0.9 + 1.35 + 0.2 = 8.05
    # Equal-weight mean would be (9+8+6+9+4)/5 = 7.20
    computed = compute_weighted_score(score_input, weights)
    assert computed == pytest.approx(8.05)

    conn = _open_db(tmp_path)
    try:
        job_a = upsert_job(
            conn,
            JobRecord(
                external_id="score:a",
                title="Museum Archive Assistant",
                company="Oakridge Museum",
                monthly_net_min=1200.0,
                monthly_net_max=1400.0,
                drive_minutes=20.0,
                status=JobStatus.INTERVIEWING,
            ),
        )
        job_b = upsert_job(
            conn,
            JobRecord(
                external_id="score:b",
                title="Bookstore Cataloger",
                company="Quiet Leaf Books",
                monthly_net_min=1150.0,
                monthly_net_max=1300.0,
                drive_minutes=25.0,
                status=JobStatus.APPLIED,
            ),
        )
        rejected_job = upsert_job(
            conn,
            JobRecord(
                external_id="score:rej",
                title="Mall Sales Rep",
                company="Loud Retail",
                status=JobStatus.REJECTED,
            ),
        )
        assert job_a.id is not None
        assert job_b.id is not None
        assert rejected_job.id is not None

        upsert_job_score(conn, job_a.id, score_input, weights)
        upsert_job_score(
            conn,
            job_a.id,
            JobScoreInput(
                phase="post",
                take_home_pay=9.0,
                enjoyability=6.0,
                travel_distance=6.0,
                privacy_odds=5.0,
                networking=4.0,
                notes="Busier front room than posting implied",
            ),
            weights,
        )
        # job_a post = 9*0.4 + 6*0.25 + 6*0.15 + 5*0.15 + 4*0.05 = 3.6 + 1.5 + 0.9 + 0.75 + 0.2 = 6.95
        # delta = 6.95 - 8.05 = -1.10

        upsert_job_score(
            conn,
            job_b.id,
            JobScoreInput(
                phase="pre",
                take_home_pay=8.0,
                enjoyability=8.0,
                travel_distance=7.0,
                privacy_odds=8.0,
                networking=7.0,
            ),
            weights,
        )
        # job_b pre = 8*0.4 + 8*0.25 + 7*0.15 + 8*0.15 + 7*0.05 = 3.2 + 2.0 + 1.05 + 1.2 + 0.35 = 7.80

        scores_a = get_job_scores(conn, job_a.id)
        assert scores_a["pre"] is not None
        assert scores_a["post"] is not None
        assert scores_a["pre"]["weighted_total"] == pytest.approx(8.05)
        assert scores_a["post"]["weighted_total"] == pytest.approx(6.95)
        assert scores_a["delta"] == pytest.approx(-1.10)

        board = get_comparison_board(conn)
        board_ids = [row["job_id"] for row in board]
        assert rejected_job.id not in board_ids
        assert board_ids == [job_b.id, job_a.id]
        assert board[0]["effective_score"] == pytest.approx(7.80)
        assert board[0]["post_score"] is None
        assert board[1]["effective_score"] == pytest.approx(6.95)
        assert board[1]["delta"] == pytest.approx(-1.10)
    finally:
        conn.close()


def _make_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    settings = Settings(
        _env_file=None,
        llm_provider="anthropic",
        db_path=tmp_path / "selkie.db",
        data_dir=tmp_path / "data",
        gmail_credentials_path=tmp_path / "data" / "gmail_credentials.json",
        gmail_token_path=tmp_path / "data" / "gmail_token.json",
    )
    app = create_app(settings)
    return TestClient(app), settings


def test_connect_gmail_without_credentials_shows_message(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    resp = client.post("/inbox/connect")
    assert resp.status_code == 200
    assert "credentials file" in resp.text.lower()


def test_connect_gmail_saves_token_from_sign_in(tmp_path: Path, monkeypatch) -> None:
    client, settings = _make_client(tmp_path)
    settings.gmail_credentials_path.parent.mkdir(parents=True, exist_ok=True)
    settings.gmail_credentials_path.write_text("{}", encoding="utf-8")

    class FakeCreds:
        def to_json(self) -> str:
            return '{"token": "abc", "client_id": "a", "client_secret": "b", "refresh_token": "r", "expiry": "2999-01-01T00:00:00Z"}'

    seen_timeouts: list[int | None] = []

    class FakeFlow:
        def run_local_server(
            self, port: int, open_browser: bool, timeout_seconds: int | None = None
        ) -> FakeCreds:
            seen_timeouts.append(timeout_seconds)
            return FakeCreds()

    monkeypatch.setattr(
        "selkie.services.gmail.InstalledAppFlow.from_client_secrets_file",
        lambda path, scopes: FakeFlow(),
    )
    resp = client.post("/inbox/connect")
    assert resp.status_code == 200
    assert settings.gmail_token_path.read_text(encoding="utf-8") == FakeCreds().to_json()
    assert "Connected" in resp.text
    assert seen_timeouts == [180]
