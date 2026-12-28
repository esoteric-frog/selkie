"""Second round of AI tester findings."""

from __future__ import annotations

from pathlib import Path
import subprocess
from urllib.parse import unquote_plus

import httpx
import pytest

from selkie.config import Settings, get_settings
from selkie.llm.client import LLMClient
from test_ai_failures import _add_job, _app, _jobs, _refuse, _vendor

_OTHER = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "http://127.0.0.1:9/v1"}


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = "") -> Path:
    env = tmp_path / ".env"
    env.write_text(text, encoding="utf-8")
    monkeypatch.setitem(Settings.model_config, "env_file", env)
    monkeypatch.setattr("selkie.config.ENV_FILE", env)
    for name in ("LLM_PROVIDER", "OPENAI_API_KEY", "CUSTOM_API_KEY", "DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    return env


def _location(response: httpx.Response) -> str:
    return unquote_plus(response.history[0].headers["location"])


def test_agy_gets_the_question_right_after_p(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"ok": true}', "")

    monkeypatch.setattr("selkie.llm.client.subprocess.run", run)
    LLMClient(Settings(_env_file=None, llm_provider="agy_cli")).complete_json("Sys", "Question")
    assert seen[seen.index("-p") + 1] == "Sys\n\nQuestion"
    assert "--disable-slash-commands" in seen


@pytest.mark.parametrize("value", ["OpenAI"])
def test_wrong_provider_word_starts_with_ai_off_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _env(tmp_path, monkeypatch, f"LLM_PROVIDER={value}\n")
    assert get_settings().llm_provider == "none"

    client, settings = _app(tmp_path, llm_provider=value)
    assert settings.llm_provider == "none"
    assert "AI is off. LLM_PROVIDER" in client.get("/settings").text

    client.post("/settings/ai", data={"llm_provider": "none"})
    assert "AI is off. LLM_PROVIDER" not in client.get("/settings").text


@pytest.mark.parametrize("reply", [_refuse, lambda: httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})])
def test_interview_prep_says_when_ai_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply
) -> None:
    client, settings = _app(tmp_path)
    _add_job(client)
    settings.llm_provider, settings.openai_api_key = "openai", "k"
    _vendor(monkeypatch, reply)
    response = client.post(f"/jobs/{_jobs(settings)[0].id}/interview-prep")
    assert "AI failed" in _location(response)
    assert "notice_type=warn" in _location(response)


def test_key_typed_while_ai_is_off_is_reported_as_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path, monkeypatch)
    client, _ = _app(tmp_path)
    response = client.post("/settings/ai", data={"llm_provider": "none", "api_key": "sk-lost"})
    assert "key was not saved" in _location(response)
    assert "sk-lost" not in env.read_text(encoding="utf-8")


@pytest.mark.parametrize("number", ["1e999", "Infinity", "NaN", "1" + "0" * 400, '"inf"'])
@pytest.mark.parametrize("field", ["take_home_pay", "ai_people_score"])
def test_unusable_ai_number_falls_back_to_built_in_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: str, field: str
) -> None:
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    content = f'{{"{field}": {number}}}'
    _vendor(monkeypatch, lambda: httpx.Response(200, json={"choices": [{"message": {"content": content}}]}))
    response = _add_job(client)
    assert response.status_code == 303
    job = _jobs(settings)[0]
    assert job.ai_fit_score is not None
    assert 1 <= job.ai_people_score <= 10


def test_remove_keys_removes_an_exported_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, monkeypatch, "export OPENAI_API_KEY=sk-SECRET-export\n")
    client, _ = _app(tmp_path)
    client.post("/settings/ai/forget-keys")
    text = env.read_text(encoding="utf-8")
    assert "sk-SECRET-export" not in text
    assert text.count("OPENAI_API_KEY") == 1


@pytest.mark.parametrize("key", ["abc${HOME}xyz", "a b${HOME}'c", "x${y:-z}$"])
def test_key_with_dollar_braces_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _env(tmp_path, monkeypatch)
    client, _ = _app(tmp_path)
    client.post("/settings/ai", data={**_OTHER, "api_key": key})
    assert get_settings().custom_api_key == key


def test_broken_web_address_gets_a_plain_message(tmp_path: Path) -> None:
    client, _ = _app(tmp_path)
    response = client.post("/settings/ai", data={**_OTHER, "llm_base_url": "https://["})
    assert response.status_code == 200
    assert "web address" in _location(response)
