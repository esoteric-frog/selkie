"""Fifth round of AI tester findings."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from selkie.config import get_settings
from selkie.models import JobStatus
from test_ai_failures import _add_job, _app, _jobs, _vendor
from test_ai_findings_round4 import _fill_profile
from test_ai_tester_findings import _env, _location


def _says(content: dict) -> Callable[[], httpx.Response]:
    body = {"choices": [{"message": {"content": json.dumps(content)}}]}
    return lambda: httpx.Response(200, json=body)


def _fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("kind", ["locked", "folder"])
def test_env_that_cannot_be_opened_keeps_the_app_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    env = _env(tmp_path, monkeypatch)
    if kind == "locked":
        env.chmod(0)
    else:
        env.unlink()
        env.mkdir()
    assert "could not read the .env" in (get_settings().llm_provider_problem or "")
    client, _ = _app(tmp_path)
    for url, data in (("/settings/ai", {"llm_provider": "none"}), ("/settings/ai/forget-keys", {})):
        assert "could not read the .env" in _location(client.post(url, data=data))


@pytest.mark.parametrize(
    "reply",
    [{"experience": [{"source_id": "zz-invented"}]}, {"source_trace": [{"foo": 1}]}, {"error": "rate limited"}],
)
def test_bad_resume_answer_approves_with_the_basic_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: dict
) -> None:
    built: list[str] = []

    def compile_pdf(rendercv_yaml: str, output_dir: Path, slug: str) -> tuple[Path, None]:
        built.append(rendercv_yaml)
        return output_dir / f"{slug}.pdf", None

    monkeypatch.setattr("selkie.services.resume.compile_rendercv_pdf", compile_pdf)
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    _fill_profile(settings.db_path)
    _add_job(client)
    _vendor(monkeypatch, _says(reply))
    job_id = _jobs(settings)[0].id
    response = client.post(f"/jobs/{job_id}/approve", data={"next_url": "/review", "enjoyability": "5"})
    notice = _location(response)
    assert "basic resume. AI failed" in notice and "notice_type=warn" in notice
    assert "source_id" not in notice and "validation error" not in notice
    assert "zz-invented" not in built[-1] and "Cataloging Assistant" in built[-1]
    assert _jobs(settings)[0].status == JobStatus.READY_TO_SUBMIT


def test_emoji_reaches_the_cli_under_a_latin_1_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cli(tmp_path, monkeypatch, """cat >/dev/null; printf '{"a": "\\360\\237\\216\\211"}'""")
    code = (
        "from selkie.config import Settings; from selkie.llm.client import LLMClient;"
        "r = LLMClient(Settings(_env_file=None, llm_provider='claude_cli'))"
        ".complete_json('s', 'party \\U0001F389'); assert r == {'a': '\\U0001F389'}, ascii(r)"
    )
    env = {**os.environ, "LC_ALL": "en_US.ISO8859-1", "PYTHONUTF8": "0"}
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")


@pytest.mark.parametrize(
    ("script", "expected"), [("exit 1", "did not start"), ("exit 0", "Finish the sign-in")]
)
def test_sign_in_notice_matches_what_happened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, expected: str
) -> None:
    _fake_cli(tmp_path, monkeypatch, script)
    client, _ = _app(tmp_path, llm_provider="claude_cli")
    assert expected in _location(client.post("/settings/ai/login"))


def test_useless_score_answer_says_ai_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _vendor(monkeypatch, _says({"error": "rate limited"}))
    client, settings = _app(tmp_path, llm_provider="openai", openai_api_key="k")
    notice = _location(client.post("/jobs/add", data={"url": "https://example.com/job", "title": "Library Clerk"}))
    assert "AI failed" in notice and "notice_type=warn" in notice
    assert "built-in rules" in _jobs(settings)[0].ai_day_to_day


def test_new_web_address_says_the_old_key_was_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(tmp_path, monkeypatch)
    client, settings = _app(
        tmp_path,
        llm_provider="openai_compatible",
        llm_model="m",
        llm_base_url="https://x.example/v1",
        custom_api_key="sk-fake",
    )
    form = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "https://y.example/v1"}
    notice = _location(client.post("/settings/ai", data=form))
    assert "Old key removed" in notice and "notice_type=warn" in notice
    again = _location(client.post("/settings/ai", data={**form, "llm_base_url": "https://z.example/v1"}))
    assert "Old key removed" not in again


def test_save_warns_when_the_terminal_overrides_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(tmp_path, monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "none")
    client, _ = _app(tmp_path)
    notice = _location(client.post("/settings/ai", data={"llm_provider": "claude_cli"}))
    assert "terminal" in notice and "LLM_PROVIDER" in notice and "notice_type=warn" in notice
    same = _location(client.post("/settings/ai", data={"llm_provider": "none"}))
    assert "terminal" not in same
