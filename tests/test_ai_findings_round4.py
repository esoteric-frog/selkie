"""Fourth round of AI tester findings."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from selkie.db import get_connection, update_master_profile
from selkie.models import JobStatus
from test_resume_and_applier import _sample_profile
from selkie.services.gmail import ingest_email_message
from test_ai_failures import _add_job, _app, _jobs, _refuse, _vendor
from test_ai_tester_findings import _env, _location


def _fill_profile(db: Path) -> None:
    conn = get_connection(db)
    try:
        update_master_profile(conn, _sample_profile())
    finally:
        conn.close()


def test_bad_ai_key_still_approves_with_the_basic_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vendor(monkeypatch, _refuse)
    monkeypatch.setattr(
        "selkie.services.resume.compile_rendercv_pdf",
        lambda rendercv_yaml, output_dir, slug: (output_dir / f"{slug}.pdf", None),
    )
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    _fill_profile(settings.db_path)
    _add_job(client)
    job_id = _jobs(settings)[0].id
    response = client.post(f"/jobs/{job_id}/approve", data={"next_url": "/review", "enjoyability": "5"})
    notice = _location(response)
    assert "AI failed" in notice and "(401)" in notice and "notice_type=warn" in notice
    assert _jobs(settings)[0].status == JobStatus.READY_TO_SUBMIT


@pytest.mark.parametrize(
    "reply", [_refuse, lambda: httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})]
)
def test_email_reply_says_when_ai_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply
) -> None:
    client, settings = _app(tmp_path)
    conn = get_connection(settings.db_path)
    record = ingest_email_message(
        conn, {"id": "m1", "from": "a@b.example", "subject": "Interview invitation", "snippet": "Hi"}
    )
    conn.close()
    _vendor(monkeypatch, reply)
    settings.llm_provider, settings.openai_api_key = "openai", "k"
    notice = _location(client.post(f"/inbox/{record.id}/draft-reply"))
    assert "AI failed" in notice and "notice_type=warn" in notice


def test_saving_an_unchanged_address_with_a_slash_keeps_the_key(tmp_path: Path) -> None:
    client, settings = _app(
        tmp_path,
        llm_provider="openai_compatible",
        llm_model="m",
        llm_base_url="https://x.example/v1/",
        custom_api_key="sk-fake",
    )
    client.post(
        "/settings/ai",
        data={"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "https://x.example/v1/"},
    )
    assert settings.custom_api_key == "sk-fake"


def test_remove_keys_removes_a_small_letter_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, monkeypatch, "anthropic_api_key=sk-SECRET\n")
    client, _ = _app(tmp_path)
    client.post("/settings/ai/forget-keys")
    assert "sk-SECRET" not in env.read_text(encoding="utf-8")


def test_remove_keys_cleans_both_env_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, monkeypatch, "ANTHROPIC_API_KEY=sk-SECRET\n")
    client, settings = _app(tmp_path)
    settings.data_dir = tmp_path / "h" / "data"
    settings.data_dir.parent.mkdir()
    client.post("/settings/ai/forget-keys")
    assert "sk-SECRET" not in env.read_text(encoding="utf-8")


def test_remove_keys_warns_about_a_terminal_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-terminal")
    client, _ = _app(tmp_path)
    notice = _location(client.post("/settings/ai/forget-keys"))
    assert "OPENAI_API_KEY" in notice and "terminal" in notice
    assert "sk-terminal" not in notice


@pytest.mark.parametrize("status", [429, 500, 529])
def test_busy_service_says_try_again_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    _vendor(monkeypatch, lambda: httpx.Response(status))
    client, _ = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    notice = _location(client.post("/settings/ai/test"))
    assert "busy or down" in notice and "Try again later" in notice
    assert "model name" not in notice


def test_save_without_a_key_says_it_is_missing(tmp_path: Path) -> None:
    client, _ = _app(tmp_path)
    notice = _location(client.post("/settings/ai", data={"llm_provider": "anthropic"}))
    assert "API key is missing" in notice and "notice_type=warn" in notice
