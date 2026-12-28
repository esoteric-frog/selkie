"""AI settings and vendor failures, as the user sees them."""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import subprocess
import time
from urllib.parse import unquote_plus

import httpx
import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings, get_settings
from selkie.db import get_connection, list_jobs
from selkie.main import create_app

KEY = "secret-key-123"
_REAL_CLIENT = httpx.Client


def _app(tmp_path: Path, **overrides: object) -> tuple[TestClient, Settings]:
    settings = Settings(
        _env_file=None, db_path=tmp_path / "selkie.db", data_dir=tmp_path / "data", **overrides
    )
    client = TestClient(create_app(settings))
    client.cookies.set("selkie_skip_welcome", "1")
    return client, settings


def _vendor(monkeypatch: pytest.MonkeyPatch, reply: Callable[[], httpx.Response]) -> None:
    transport = httpx.MockTransport(lambda request: reply())
    monkeypatch.setattr(
        "selkie.llm.client.httpx.Client", lambda **kwargs: _REAL_CLIENT(transport=transport)
    )


def _refuse() -> httpx.Response:
    return httpx.Response(401, json={"error": "bad key"})


def _jobs(settings: Settings) -> list:
    conn = get_connection(settings.db_path)
    try:
        return list_jobs(conn)
    finally:
        conn.close()


def _add_job(client: TestClient) -> httpx.Response:
    return client.post(
        "/jobs/add",
        data={"url": "https://example.com/job", "title": "Library Clerk"},
        follow_redirects=False,
    )


@pytest.mark.parametrize("provider", ["gemini", "anthropic", "openai"])
def test_key_never_reaches_page_address_or_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, provider: str
) -> None:
    _vendor(monkeypatch, _refuse)
    caplog.set_level(logging.DEBUG)
    client, settings = _app(tmp_path, llm_provider=provider, **{f"{provider}_api_key": KEY})
    _add_job(client)
    job_id = _jobs(settings)[0].id
    approve = client.post(
        f"/jobs/{job_id}/approve",
        data={"next_url": "/review", "enjoyability": "5"},
        follow_redirects=False,
    )
    test = client.post("/settings/ai/test", follow_redirects=False)
    for resp in (approve, test):
        assert KEY not in unquote_plus(resp.headers["location"])
    assert KEY not in caplog.text


def test_sample_jobs_all_load_and_say_ai_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vendor(monkeypatch, _refuse)
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key=KEY)
    resp = client.post("/jobs/seed-sample", follow_redirects=False)
    assert resp.status_code == 303
    assert "AI failed" in unquote_plus(resp.headers["location"])
    jobs = _jobs(settings)
    assert len(jobs) == 5
    assert all(job.ai_day_to_day and job.ai_fit_score is not None for job in jobs)


def test_job_added_by_link_has_summary_and_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vendor(monkeypatch, _refuse)
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key=KEY)
    notice = unquote_plus(_add_job(client).headers["location"])
    assert "AI failed" in notice and "notice_type=warn" in notice
    assert _jobs(settings)[0].ai_fit_score is not None


def test_review_shows_the_ai_error_instead_of_spinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _app(tmp_path)
    _add_job(client)
    conn = get_connection(settings.db_path)
    with conn:
        conn.execute("UPDATE jobs SET ai_day_to_day = NULL, ai_requirements = NULL")
    conn.close()
    _vendor(monkeypatch, _refuse)
    settings.llm_provider, settings.openai_api_key = "openai", KEY
    client.post(f"/jobs/{_jobs(settings)[0].id}/shortlist")
    deadline = time.time() + 5
    while client.get("/jobs/scan/status").json()["pending_overviews"] and time.time() < deadline:
        time.sleep(0.05)
    page = client.get("/review").text
    assert "Generating detailed overview" not in page
    assert "AI failed" in page


@pytest.mark.parametrize(
    "form",
    [
        {"llm_base_url": "http://example.com/v1", "llm_model": "m1"},
        {"llm_base_url": "https://example.com/v1", "llm_model": " "},
    ],
)
def test_refused_save_changes_nothing(tmp_path: Path, form: dict[str, str]) -> None:
    client, settings = _app(tmp_path)
    resp = client.post(
        "/settings/ai",
        data={"llm_provider": "openai_compatible", **form},
        follow_redirects=False,
    )
    assert "notice_type=error" in resp.headers["location"]
    assert (settings.llm_provider, settings.llm_model) == ("none", None)
    assert not (tmp_path / ".env").exists()


def test_saved_choice_and_odd_characters_survive_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert Path(Settings.model_config["env_file"]).is_absolute()
    monkeypatch.setitem(Settings.model_config, "env_file", tmp_path / ".env")
    client = TestClient(create_app(Settings(db_path=tmp_path / "selkie.db")))
    for model, key in [("my model #2", "abc #def"), ("it's \\ odd", '"quoted')]:
        client.post(
            "/settings/ai",
            data={
                "llm_provider": "openai_compatible",
                "llm_base_url": "http://localhost:11434/v1",
                "llm_model": model,
                "api_key": key,
            },
        )
        restarted = Settings()
        assert restarted.llm_provider == "openai_compatible"
        assert (restarted.llm_model, restarted.custom_api_key) == (model, key)


def test_absolute_data_folder_reads_the_file_it_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", tmp_path / "none.env")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    client, _ = _app(tmp_path)
    client.post("/settings/ai", data={"llm_provider": "openai", "api_key": KEY})
    assert get_settings().openai_api_key == KEY


def test_old_model_name_does_not_follow_a_new_provider(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    client.post("/settings/ai", data={"llm_provider": "openai", "llm_model": "gpt-4o"})
    client.post("/settings/ai", data={"llm_provider": "anthropic", "llm_model": "gpt-4o"})
    assert settings.llm_model is None
    client.post("/settings/ai", data={"llm_provider": "openai", "llm_model": "gpt-4.1"})
    assert settings.llm_model == "gpt-4.1"


def test_saved_keys_can_be_removed_while_ai_is_off(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    client.post("/settings/ai", data={"llm_provider": "openai", "api_key": KEY})
    client.post("/settings/ai", data={"llm_provider": "none"})
    assert "/settings/ai/forget-keys" in client.get("/settings").text
    client.post("/settings/ai/forget-keys")
    assert not settings.openai_api_key
    assert KEY not in (tmp_path / ".env").read_text(encoding="utf-8")
    assert "/settings/ai/forget-keys" not in client.get("/settings").text


@pytest.mark.parametrize(
    ("key", "reply"),
    [
        (KEY, lambda: httpx.Response(200, json={"odd": 1})),
        (KEY, lambda: httpx.Response(200, text="<html>")),
        (KEY, lambda: httpx.Response(200, json=[1])),
        ("abc\u2019", _refuse),
    ],
)
def test_connection_test_errors_use_plain_words(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    reply: Callable[[], httpx.Response],
) -> None:
    _vendor(monkeypatch, reply)
    client, _ = _app(tmp_path, llm_provider="openai", openai_api_key=key)
    notice = unquote_plus(
        client.post("/settings/ai/test", follow_redirects=False).headers["location"]
    )
    assert "AI test failed: The " in notice
    for jargon in ("'choices'", "codec", "Expecting value", "object has no"):
        assert jargon not in notice


def test_slow_cli_reports_a_timeout_without_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(cmd: list[str], **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr("selkie.llm.client.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("selkie.llm.client.subprocess.run", slow)
    client, _ = _app(tmp_path, llm_provider="agy_cli")
    notice = unquote_plus(
        client.post("/settings/ai/test", follow_redirects=False).headers["location"]
    )
    assert "took too long" in notice
    assert "Reply with" not in notice
