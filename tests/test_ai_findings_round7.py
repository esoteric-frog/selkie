"""Seventh round of AI tester findings."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
from urllib.parse import unquote_plus

import pytest

from selkie.config import Settings, get_settings
from selkie.llm.client import LLMClient, LLMError
from test_ai_failures import _add_job, _app, _jobs, _refuse, _vendor
from test_ai_findings_round5 import _says
from test_ai_tester_findings import _location

_KEY = {"llm_provider": "openai", "openai_api_key": "k"}


@pytest.mark.parametrize("blank", ["", " "])
def test_blank_terminal_setting_does_not_hide_the_saved_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-fake\n")
    monkeypatch.setitem(Settings.model_config, "env_file", env)
    monkeypatch.setenv("ANTHROPIC_API_KEY", blank)
    assert get_settings().anthropic_api_key == "sk-fake"


@pytest.fixture
def locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Lock .env files the way Finder does, and unlock them afterwards."""
    paths: list[Path] = []

    def lock(path: Path, text: str) -> Path:
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        os.chflags(path, stat.UF_IMMUTABLE)
        paths.append(path)
        return path

    monkeypatch.setitem(Settings.model_config, "env_file", tmp_path / ".env")
    yield lock
    for path in paths:
        os.chflags(path, 0)


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="needs file flags")
def test_save_to_a_locked_env_changes_nothing(tmp_path: Path, locked) -> None:
    env = locked(tmp_path / ".env", "LLM_PROVIDER=none\n")
    client, settings = _app(tmp_path)
    notice = _location(client.post("/settings/ai", data={"llm_provider": "openai", "api_key": "sk-fake"}))
    assert "Nothing changed" in notice and "notice_type=error" in notice
    assert (settings.llm_provider, settings.openai_api_key) == ("none", None)
    assert env.read_text() == "LLM_PROVIDER=none\n"


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="needs file flags")
def test_forget_keys_with_one_locked_env_changes_nothing(tmp_path: Path, locked) -> None:
    app_env = locked(tmp_path / ".env", "OPENAI_API_KEY=old\n")
    data_env = tmp_path / "home" / ".env"
    data_env.parent.mkdir()
    data_env.write_text("OPENAI_API_KEY=new\n")
    client, settings = _app(tmp_path, openai_api_key="new")
    settings.data_dir = tmp_path / "home" / "data"
    notice = _location(client.post("/settings/ai/forget-keys"))
    assert "Nothing changed" in notice
    assert settings.openai_api_key == "new"
    assert data_env.read_text() == "OPENAI_API_KEY=new\n"
    assert app_env.read_text() == "OPENAI_API_KEY=old\n"


@pytest.mark.parametrize("path", ["/", "/jobs/{}"])
def test_old_ai_error_goes_away_when_ai_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _vendor(monkeypatch, _refuse)
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    settings.llm_provider = "none"
    page = client.get(path.format(_jobs(settings)[0].id)).text
    assert "AI failed" not in page


@pytest.mark.parametrize("path", ["/", "/jobs/{}"])
def test_pages_try_again_after_the_key_is_fixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _vendor(monkeypatch, _refuse)
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    _vendor(monkeypatch, _says({"ai_day_to_day": "REAL AI TEXT"}))
    client.get(path.format(_jobs(settings)[0].id))
    client.app.state.enrich_pool.shutdown(wait=True)
    assert _jobs(settings)[0].ai_day_to_day == "REAL AI TEXT"


def test_codex_error_shows_the_reason_not_the_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    banner = "OpenAI Codex\n" + "workdir: /some/long/folder/name\n" * 30
    monkeypatch.setattr(
        "selkie.llm.client.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", banner + "ERROR: You've hit your usage limit\n"
        ),
    )
    _, settings = _app(tmp_path, llm_provider="codex_cli")
    with pytest.raises(LLMError) as err:
        LLMClient(settings).complete_json("s", "u")
    assert "You've hit your usage limit" in str(err.value)[:200]


@pytest.mark.parametrize("address", ["http://localhost:abc", "https://example.com:99999/v1"])
def test_address_with_a_bad_port_is_not_saved(tmp_path: Path, address: str) -> None:
    client, settings = _app(tmp_path)
    form = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": address}
    notice = unquote_plus(_location(client.post("/settings/ai", data=form)))
    assert "web address" in notice and "notice_type=error" in notice
    assert settings.llm_provider == "none"
