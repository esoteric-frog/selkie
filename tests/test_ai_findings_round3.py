"""Third round of AI tester findings."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from selkie.config import get_settings
from test_ai_failures import _add_job, _app, _jobs, _vendor
from test_ai_tester_findings import _OTHER, _env, _location


def _reply(content: str):
    return lambda: httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_interview_prep_failure_message_is_on_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _app(tmp_path)
    _add_job(client)
    settings.llm_provider, settings.openai_api_key = "openai", "k"
    _vendor(monkeypatch, _reply("{}"))
    job = _jobs(settings)[0].id
    response = client.post(f"/jobs/{job}/interview-prep")
    assert "AI failed, so built-in questions were used." in response.text
    assert response.history[0].headers["location"].endswith("#interview-prep")


def test_other_keeps_the_typed_model_name(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    client.post("/settings/ai", data={"llm_provider": "openai", "llm_model": "gpt-4o", "api_key": "k"})
    client.post(
        "/settings/ai",
        data={"llm_provider": "openai_compatible", "llm_model": "gpt-4o", "llm_base_url": "https://a.example/v1"},
    )
    assert (settings.llm_provider, settings.llm_model) == ("openai_compatible", "gpt-4o")


def test_cleared_model_name_is_reported_and_can_be_typed_again(tmp_path: Path) -> None:
    client, settings = _app(tmp_path)
    client.post("/settings/ai", data={"llm_provider": "openai", "llm_model": "my-model"})
    data = {"llm_provider": "anthropic", "llm_model": "my-model"}
    assert "model name was cleared" in _location(client.post("/settings/ai", data=data))
    client.post("/settings/ai", data=data)
    assert settings.llm_model == "my-model"


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_env_file_that_is_not_utf8_starts_with_ai_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    env = _env(tmp_path, monkeypatch)
    env.write_bytes("LLM_PROVIDER=openai\nOPENAI_API_KEY=sk-é\n".encode(encoding))
    before = env.read_bytes()
    settings = get_settings()
    assert settings.llm_provider == "none"
    assert "UTF-8" in settings.llm_provider_problem

    client, _ = _app(tmp_path)
    for path in ("/settings/ai", "/settings/ai/forget-keys"):
        response = client.post(path, data={"llm_provider": "none"})
        assert "UTF-8" in _location(response)
        assert "notice_type=error" in _location(response)
    assert env.read_bytes() == before


def test_remove_keys_works_on_a_file_with_a_bom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, monkeypatch)
    env.write_text("OPENAI_API_KEY=sk-fake-SECRET\n", encoding="utf-8-sig")
    assert get_settings().openai_api_key == "sk-fake-SECRET"
    client, _ = _app(tmp_path)
    client.post("/settings/ai/forget-keys")
    assert "sk-fake-SECRET" not in env.read_text(encoding="utf-8")


@pytest.mark.parametrize("break_char", ["\u2028", "\u2029", "\x85", "\x0c"])
def test_hidden_line_break_is_removed_from_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, break_char: str
) -> None:
    _env(tmp_path, monkeypatch)
    client, settings = _app(tmp_path)
    client.post("/settings/ai", data={**_OTHER, "api_key": f"sk-ab{break_char}cd"})
    assert settings.custom_api_key == "sk-abcd"
    client.post("/settings/ai", data=_OTHER)
    assert get_settings().custom_api_key == "sk-abcd"


def test_sign_in_with_a_broken_app_says_it_did_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = tmp_path / "codex"
    broken.write_text("not a program", encoding="utf-8")
    broken.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    client, _ = _app(tmp_path, llm_provider="codex_cli")
    response = client.post("/settings/ai/login")
    assert response.status_code == 200
    assert "did not start" in _location(response)
    page = client.get("/settings").text
    assert "did not start" in page
    assert "App not found" not in page


def test_google_choice_without_the_app_says_to_install_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    client, _ = _app(tmp_path, llm_provider="agy_cli")
    assert "Install Antigravity" in client.get("/settings").text
    assert "Install Antigravity" in _location(client.post("/settings/ai/test"))


def test_bad_character_from_ai_falls_back_to_built_in_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    _vendor(monkeypatch, _reply('{"ai_day_to_day":"\\ud800"}'))
    assert _add_job(client).status_code == 303
    assert "built-in rules" in _jobs(settings)[0].ai_day_to_day


@pytest.mark.parametrize(
    "reply", [_reply("[" * 100_000), lambda: httpx.Response(200, content=b"[" * 100_000)]
)
def test_deeply_nested_reply_gets_a_plain_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply
) -> None:
    client, _ = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    _vendor(monkeypatch, reply)
    notice = _location(client.post("/settings/ai/test"))
    assert "could not read" in notice
    assert "recursion" not in notice


@pytest.mark.parametrize("bad_file", ["app", "data"])
def test_one_unreadable_env_file_keeps_the_other_and_blocks_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_file: str
) -> None:
    app_env = _env(tmp_path, monkeypatch)
    data_env = tmp_path / "home" / ".env"
    data_env.parent.mkdir()
    data_dir = tmp_path / "home" / "data"
    if bad_file == "app":
        monkeypatch.setenv("DATA_DIR", str(data_dir))
        app_env.write_bytes("X=1\n".encode("utf-16"))
        data_env.write_text("LLM_MODEL=kept\n", encoding="utf-8")
    else:
        app_env.write_text(f"DATA_DIR={data_dir}\n", encoding="utf-8")
        data_env.write_bytes("X=1\n".encode("utf-16"))
    before = (app_env.read_bytes(), data_env.read_bytes())

    settings = get_settings()
    assert settings.data_dir == data_dir
    assert settings.llm_provider == "none"
    assert "UTF-8" in settings.llm_provider_problem
    if bad_file == "app":
        assert settings.llm_model == "kept"

    client, app_settings = _app(tmp_path)
    app_settings.data_dir = data_dir
    response = client.post("/settings/ai", data={"llm_provider": "none"})
    assert "notice_type=error" in _location(response)
    assert (app_env.read_bytes(), data_env.read_bytes()) == before


def test_deeply_nested_json_object_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    _vendor(monkeypatch, _reply('{"experience": ' + "[" * 1000 + "]" * 1000 + "}"))
    assert "could not read" in _location(client.post("/settings/ai/test"))
