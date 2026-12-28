"""Eighth round of AI tester findings."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from selkie.config import Settings, get_settings
from selkie.llm.client import LLMClient
from test_ai_failures import _app


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str) -> Settings:
    env = tmp_path / ".env"
    env.write_text(line + "\n")
    monkeypatch.setitem(Settings.model_config, "env_file", env)
    for name in ("CLI_TIMEOUT_SECONDS", "LLM_PROVIDER", "DB_PATH", "DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    return get_settings()


@pytest.mark.parametrize("value", ["", " ", "2m", "0", "-5"])
def test_unusable_cli_timeout_uses_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    settings = _load(tmp_path, monkeypatch, f"CLI_TIMEOUT_SECONDS={value}")
    assert settings.cli_timeout_seconds == 120


def test_good_cli_timeout_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _load(tmp_path, monkeypatch, "CLI_TIMEOUT_SECONDS=30").cli_timeout_seconds == 30


@pytest.mark.parametrize("name", ["DB_PATH", "DATA_DIR"])
def test_blank_path_uses_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    settings = _load(tmp_path, monkeypatch, f"{name}=")
    assert (settings.db_path, settings.data_dir) == (Path("data/selkie.db"), Path("data"))


@pytest.mark.parametrize("value", ["", " "])
def test_blank_ai_choice_is_off_without_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    settings = _load(tmp_path, monkeypatch, f"LLM_PROVIDER='{value}'")
    assert (settings.llm_provider, settings.llm_provider_problem) == ("none", None)
    client, _ = _app(tmp_path, llm_provider=value)
    assert "AI is off. LLM_PROVIDER" not in client.get("/settings").text


@pytest.mark.parametrize("suffix", ["", "/", "/chat/completions", "/chat/completions/"])
def test_full_chat_address_is_not_doubled(suffix: str) -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    settings = Settings(
        _env_file=None,
        llm_provider="openai_compatible",
        llm_model="m",
        llm_base_url=f"http://fake.test/v1{suffix}",
    )
    LLMClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(answer))).complete_json("s", "u")
    assert seen == ["http://fake.test/v1/chat/completions"]
