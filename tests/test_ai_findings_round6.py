"""Sixth round of AI tester findings."""

from __future__ import annotations

from pathlib import Path
import re

import httpx
import pytest

from selkie.db import get_connection
from selkie.llm.client import LLMClient
from selkie.services.gmail import classify_email
from selkie.services.interview import get_interview_prep
from test_ai_failures import _add_job, _app, _jobs, _refuse, _vendor
from test_ai_findings_round5 import _says
from test_ai_tester_findings import _location

_KEY = {"llm_provider": "openai", "openai_api_key": "k"}


def test_broken_ai_keeps_the_good_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _vendor(monkeypatch, _says({"ai_day_to_day": "REAL AI TEXT", "take_home_pay": 7}))
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    good = _jobs(settings)[0]
    _vendor(monkeypatch, _refuse)
    client.post(f"/jobs/{good.id}/shortlist")
    after = _jobs(settings)[0]
    assert after.ai_day_to_day == "REAL AI TEXT"
    assert after.ai_fit_score == good.ai_fit_score


def test_review_retries_a_job_once_ai_works_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vendor(monkeypatch, _refuse)
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    job_id = _jobs(settings)[0].id
    client.post(f"/jobs/{job_id}/shortlist")
    _vendor(monkeypatch, _says({"ai_day_to_day": "REAL AI TEXT"}))
    client.get("/review")
    client.app.state.enrich_pool.shutdown(wait=True)
    assert _jobs(settings)[0].ai_day_to_day == "REAL AI TEXT"


def test_broken_ai_keeps_the_good_interview_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    questions = ["AI-Q1", "AI-Q2", "AI-Q3", "AI-Q4"]
    _vendor(monkeypatch, _says({"role_questions": questions}))
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    job_id = _jobs(settings)[0].id
    client.post(f"/jobs/{job_id}/interview-prep")
    _vendor(monkeypatch, _refuse)
    notice = _location(client.post(f"/jobs/{job_id}/interview-prep"))
    assert "old questions were kept" in notice and "notice_type=warn" in notice
    conn = get_connection(settings.db_path)
    try:
        assert get_interview_prep(conn, job_id).role_questions == questions
    finally:
        conn.close()


def test_wrong_gemini_key_says_to_check_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = {"code": 400, "message": "API key not valid. Please pass a valid API key.",
             "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}
    _vendor(monkeypatch, lambda: httpx.Response(400, json={"error": error}))
    client, _ = _app(tmp_path, llm_provider="gemini", gemini_api_key="AIzaFAKE")
    assert "Check your API key." in _location(client.post("/settings/ai/test"))


@pytest.mark.parametrize("reply", [_refuse, _says({"classification": "banana"})])
def test_email_sorting_keeps_the_ai_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply
) -> None:
    _vendor(monkeypatch, reply)
    _, settings = _app(tmp_path, **_KEY)
    llm = LLMClient(settings)
    classify_email("Hello", "Hi there", "a@b.example", llm_client=llm)
    assert llm.last_error


def test_gmail_sync_warns_when_ai_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def sync(conn, settings, llm_client=None) -> dict:
        classify_email("Hello", "Hi there", "a@b.example", llm_client=llm_client)
        return {"connected": True, "synced": 1}

    monkeypatch.setattr("selkie.routes.inbox.sync_gmail_inbox", sync)
    _vendor(monkeypatch, _refuse)
    client, _ = _app(tmp_path, **_KEY)
    notice = _location(client.post("/inbox/sync"))
    assert "AI failed" in notice and "notice_type=warn" in notice


def test_unused_web_address_cannot_block_the_save(tmp_path: Path) -> None:
    client, _ = _app(tmp_path, llm_base_url="openrouter.ai/api/v1")
    field = re.search(r'<input id="llm_base_url"[^>]*>', client.get("/settings").text).group(0)
    assert 'type="text"' in field and "pattern=" not in field and "required" not in field
