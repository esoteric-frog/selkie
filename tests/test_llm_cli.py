"""Tests for local CLI LLM providers, JSON extraction, and Settings AI account UI."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from fastapi.testclient import TestClient
import pytest

from selkie.config import Settings
from selkie.llm.client import (
    LLMClient,
    _parse_json_object,
    detect_available_cli_providers,
)
from selkie.main import create_app


def test_is_configured_and_detect_cli_vs_api(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bins = {
        "claude": "/usr/local/bin/claude",
        "codex": None,
        "agy": "/opt/homebrew/bin/agy",
    }
    monkeypatch.setattr("selkie.llm.client.shutil.which", lambda name: fake_bins.get(name))

    detected = detect_available_cli_providers()
    assert detected == {
        "claude_cli": "/usr/local/bin/claude",
        "codex_cli": None,
        "agy_cli": "/opt/homebrew/bin/agy",
    }

    assert LLMClient(Settings(_env_file=None, llm_provider="claude_cli")).is_configured is True
    assert LLMClient(Settings(_env_file=None, llm_provider="codex_cli")).is_configured is False
    assert LLMClient(Settings(_env_file=None, llm_provider="agy_cli")).is_configured is True

    assert LLMClient(Settings(_env_file=None, llm_provider="anthropic")).is_configured is False
    assert (
        LLMClient(
            Settings(_env_file=None, llm_provider="anthropic", anthropic_api_key="sk-test")
        ).is_configured
        is True
    )
    assert LLMClient(Settings(_env_file=None, llm_provider="openai")).is_configured is False
    assert (
        LLMClient(
            Settings(_env_file=None, llm_provider="openai", openai_api_key="sk-openai")
        ).is_configured
        is True
    )
    assert LLMClient(Settings(_env_file=None, llm_provider="gemini")).is_configured is False
    assert (
        LLMClient(
            Settings(_env_file=None, llm_provider="gemini", gemini_api_key="gem-key")
        ).is_configured
        is True
    )


def test_model_name_for_cli_providers_defaults_to_empty() -> None:
    default_cli = LLMClient(Settings(_env_file=None, llm_provider="claude_cli", llm_model="   "))
    assert default_cli.model_name == ""

    custom_cli = LLMClient(Settings(_env_file=None, llm_provider="agy_cli", llm_model=" gemini-2.5-pro "))
    assert custom_cli.model_name == "gemini-2.5-pro"

    default_api = LLMClient(Settings(_env_file=None, llm_provider="anthropic"))
    assert default_api.model_name == "claude-sonnet-5-6"


def test_parse_json_object_extracts_from_fences_and_stray_chatter() -> None:
    fenced = '```json\n{"ok": true, "score": 8.5}\n```'
    assert _parse_json_object(fenced) == {"ok": True, "score": 8.5}

    chatter = (
        "[cli] Loading session...\n"
        "Here is your result:\n"
        "```json\n"
        '{"summary": "Archive assistant", "fit": 9}\n'
        "```\n"
        "[cli] Done in 1.2s\n"
    )
    assert _parse_json_object(chatter) == {"summary": "Archive assistant", "fit": 9}


def test_claude_cli_command_and_json_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["input"] = input
        captured["capture_output"] = capture_output
        captured["text"] = text
        captured["timeout"] = timeout
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout='Status: ready\n```json\n{"provider": "claude", "score": 9}\n```\n',
            stderr="",
        )

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run)

    client = LLMClient(
        Settings(_env_file=None, llm_provider="claude_cli", llm_model="claude-sonnet-4-5", cli_timeout_seconds=90)
    )
    result = client.complete_json("Return JSON only.", "Evaluate this posting.")
    assert result == {"provider": "claude", "score": 9}
    assert captured["cmd"] == [
        "claude",
        "-p",
        "--tools",
        "",
        "--strict-mcp-config",
        "--output-format",
        "text",
        "--system-prompt",
        "Return JSON only.",
        "--model",
        "claude-sonnet-4-5",
    ]
    assert captured["input"] == "Evaluate this posting."
    assert captured["capture_output"] is True
    assert captured["text"] is True
    assert captured["timeout"] == 90


def test_codex_cli_reads_output_file_falls_back_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[Path] = []
    captured: dict[str, Any] = {}

    def fake_run_file(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["input"] = input
        captured["timeout"] = timeout
        out_path = Path(cmd[cmd.index("-o") + 1])
        seen_paths.append(out_path)
        out_path.write_text('{"provider": "codex", "via": "file"}', encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ignored", stderr="")

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run_file)

    client = LLMClient(Settings(_env_file=None, llm_provider="codex_cli", llm_model="gpt-5"))
    res = client.complete_json("System prompt", "User prompt")
    assert res == {"provider": "codex", "via": "file"}
    assert captured["cmd"][:7] == [
        "codex",
        "exec",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ignore-user-config",
    ]
    assert captured["cmd"][captured["cmd"].index("-o") + 2 :] == ["-", "-m", "gpt-5"]
    assert captured["input"] == "System prompt\n\nUser prompt"
    assert len(seen_paths) == 1
    assert not seen_paths[0].exists()

    def fake_run_stdout_fallback(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[cmd.index("-o") + 1])
        seen_paths.append(out_path)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout='codex log\n{"provider": "codex", "via": "stdout"}\n',
            stderr="",
        )

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run_stdout_fallback)
    client_default = LLMClient(Settings(_env_file=None, llm_provider="codex_cli"))
    fallback_res = client_default.complete_json("Sys", "Usr")
    assert fallback_res == {"provider": "codex", "via": "stdout"}
    assert not seen_paths[1].exists()


def test_agy_cli_command_and_nonzero_error(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run_ok(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["input"] = input
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout='Loaded workspace\n{"provider": "agy", "ok": true}\n',
            stderr="",
        )

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run_ok)
    client = LLMClient(Settings(_env_file=None, llm_provider="agy_cli"))
    assert client.complete_json("Sys", "Prompt") == {"provider": "agy", "ok": True}
    assert captured["cmd"] == [
        "agy",
        "-p",
        "Sys\n\nPrompt",
        "--disable-slash-commands",
        "--settings",
        '{"permissions": {"deny": ["mcp(*)", "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)"]}}',
        "--output-format",
        "text",
        "--effort",
        "low",
    ]
    assert captured["input"] is None

    def fake_run_fail(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=2,
            stdout="",
            stderr="Not signed in to local account",
        )

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run_fail)
    with pytest.raises(RuntimeError, match="Not signed in to local account"):
        client.complete_json("Sys", "Prompt")


def test_settings_ai_route_renders_status_and_persists_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Existing config\nDB_PATH=custom/selkie.db\nLLM_PROVIDER=anthropic\nORS_API_KEY=ors-123\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "selkie.llm.client.shutil.which",
        lambda name: f"/usr/local/bin/{name}" if name in {"claude", "agy"} else None,
    )

    settings = Settings(
        _env_file=None,
        llm_provider="anthropic",
        db_path=tmp_path / "selkie.db",
        data_dir=tmp_path / "data",
        gmail_credentials_path=tmp_path / "data" / "gmail_credentials.json",
        gmail_token_path=tmp_path / "data" / "gmail_token.json",
    )
    app = create_app(settings)
    client = TestClient(app)

    page = client.get("/settings")
    assert page.status_code == 200
    assert "\u2014" not in page.text
    assert "AI account" in page.text
    assert "My Claude account" in page.text
    assert "My ChatGPT account" in page.text
    assert "Off (no AI)" in page.text

    post_resp = client.post(
        "/settings/ai",
        data={"llm_provider": "agy_cli", "llm_model": "gemini-2.5-flash"},
    )
    assert post_resp.status_code == 200
    assert settings.llm_provider == "agy_cli"
    assert settings.llm_model == "gemini-2.5-flash"

    env_text = env_file.read_text(encoding="utf-8")
    assert "# Existing config" in env_text
    assert "DB_PATH=custom/selkie.db" in env_text
    assert "ORS_API_KEY=ors-123" in env_text
    assert "LLM_PROVIDER=agy_cli" in env_text
    assert "LLM_MODEL=gemini-2.5-flash" in env_text

    # Clearing model override preserves keys and updates LLM_MODEL to blank.
    clear_resp = client.post(
        "/settings/ai",
        data={"llm_provider": "claude_cli", "llm_model": ""},
    )
    assert clear_resp.status_code == 200
    assert settings.llm_provider == "claude_cli"
    assert settings.llm_model is None
    updated_env = env_file.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=claude_cli" in updated_env
    assert "LLM_MODEL=" in updated_env
    assert "ORS_API_KEY=ors-123" in updated_env

    # Invalid provider is rejected cleanly without mutating state.
    bad_resp = client.post(
        "/settings/ai",
        data={"llm_provider": "invalid_provider", "llm_model": "x"},
    )
    assert bad_resp.status_code == 200
    assert "Unsupported AI provider" in bad_resp.text
    assert settings.llm_provider == "claude_cli"
