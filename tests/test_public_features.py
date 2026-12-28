from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.db import get_connection, get_job, get_user_preferences, upsert_job
from selkie.llm.client import LLMClient
from selkie.main import create_app
from selkie.models import JobRecord, JobStatus
from selkie.services.filters import blocked_title_word


def _app(tmp_path: Path) -> tuple[TestClient, Settings]:
    settings = Settings(
        _env_file=None, db_path=tmp_path / "selkie.db", data_dir=tmp_path / "data"
    )
    return TestClient(create_app(settings)), settings


def test_blocked_title_word_matches_whole_words_only() -> None:
    assert blocked_title_word("Senior Clerk", ["senior"]) == "senior"
    assert blocked_title_word("Delivery Drivers", ["driver"]) == "driver"
    assert blocked_title_word("Salesforce Analyst", ["sales"]) is None


def test_fresh_install_opens_setup_and_skip_is_remembered(tmp_path: Path) -> None:
    client, _ = _app(tmp_path)
    assert client.get("/", follow_redirects=False).headers["location"] == "/welcome"
    assert "Set up Selkie" in client.get("/welcome").text
    client.get("/welcome/skip")
    assert client.get("/", follow_redirects=False).status_code == 200


def test_blocking_a_word_rejects_queued_jobs_and_survives_settings_save(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    conn = get_connection(settings.db_path)
    bad = upsert_job(conn, JobRecord(external_id="t:1", title="Store Manager", company="A"))
    good = upsert_job(conn, JobRecord(external_id="t:2", title="Library Clerk", company="B"))
    client.post("/settings/blocked-titles", data={"words": "manager, Manager"})
    client.post("/settings/preferences", data={"home_address": ""})
    assert get_user_preferences(conn).title_dealbreakers == ["manager"]
    assert get_job(conn, bad.id).status == JobStatus.REJECTED
    assert get_job(conn, good.id).status == JobStatus.QUEUED
    conn.close()


def test_uploaded_resume_must_be_a_pdf(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    target = settings.data_dir / "uploaded_resume.pdf"
    client.post("/profile/resume-pdf", files={"resume": ("a.pdf", b"not a pdf")})
    assert not target.exists()
    client.post("/profile/resume-pdf", files={"resume": ("a.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")})
    assert target.read_bytes() == b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def test_other_websites_cannot_change_settings(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    resp = client.post(
        "/settings/ai", data={"llm_provider": "openai"}, headers={"origin": "https://evil.example"}
    )
    assert resp.status_code == 403
    assert settings.llm_provider == "none"
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_saved_key_is_never_shown_or_sent_to_a_new_server(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    data = {"llm_provider": "openai_compatible", "llm_model": "m"}
    client.post("/settings/ai", data=data | {"llm_base_url": "https://a.example/v1", "api_key": "sk-one"})
    assert "sk-one" not in client.get("/settings").text
    client.post("/settings/ai", data=data | {"llm_base_url": "https://b.example/v1"})
    assert settings.custom_api_key is None
    client.post("/settings/ai", data=data | {"llm_base_url": "http://c.example/v1"})
    assert settings.llm_base_url == "https://b.example/v1"


def test_any_openai_compatible_provider_is_called_at_its_address() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    settings = Settings(
        _env_file=None,
        llm_provider="openai_compatible",
        llm_base_url="http://127.0.0.1:11434/v1",
        llm_model="llama",
    )
    client = LLMClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.is_configured
    assert client.complete_json("s", "u") == {"ok": True}
    assert seen == ["http://127.0.0.1:11434/v1/chat/completions"]
