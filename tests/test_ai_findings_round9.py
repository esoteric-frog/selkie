"""Ninth round of AI tester findings."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from test_ai_failures import _add_job, _app, _jobs, _vendor
from test_ai_findings_round5 import _says
from test_ai_tester_findings import _location

_KEY = {"llm_provider": "openai", "openai_api_key": "k"}


def _counting_refusal(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def refuse() -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": "bad key"})

    _vendor(monkeypatch, refuse)
    return calls


def _open(client, path: str) -> None:
    client.get(path)
    pool = getattr(client.app.state, "enrich_pool", None)
    if pool:
        pool.shutdown(wait=True)
        client.app.state.enrich_pool = None


@pytest.mark.parametrize("path", ["/", "/review", "/jobs/{}"])
def test_bad_key_is_not_called_on_every_page_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    calls = _counting_refusal(monkeypatch)
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    job_id = _jobs(settings)[0].id
    if path == "/review":
        client.post(f"/jobs/{job_id}/shortlist")
        _open(client, "/settings")
    _open(client, path.format(job_id))
    after_first = len(calls)
    _open(client, path.format(job_id))
    _open(client, path.format(job_id))
    assert len(calls) == after_first


@pytest.mark.parametrize("ask", ["/settings/ai/test", "/settings/ai"])
def test_asking_again_lets_the_page_try_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ask: str
) -> None:
    _counting_refusal(monkeypatch)
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    _open(client, "/")
    _vendor(monkeypatch, _says({"ai_day_to_day": "REAL AI TEXT"}))
    client.post(ask, data={"llm_provider": "openai"})
    _open(client, "/")
    assert _jobs(settings)[0].ai_day_to_day == "REAL AI TEXT"


@pytest.mark.parametrize("tag", ["think", "thinking"])
def test_thinking_text_before_the_answer_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    text = f'<{tag}>Return {{ok}} now</{tag}>\n```json\n{{"ok": true}}\n```'
    _vendor(monkeypatch, lambda: httpx.Response(200, json={"choices": [{"message": {"content": text}}]}))
    client, _ = _app(tmp_path, **_KEY)
    assert "AI connection works" in _location(client.post("/settings/ai/test"))


@pytest.mark.parametrize(
    ("old", "new"),
    [("", "/chat/completions"), ("/chat/completions", ""), ("/", "/chat/completions/")],
)
def test_same_server_keeps_the_key(tmp_path: Path, old: str, new: str) -> None:
    base = "http://127.0.0.1:9/v1"
    client, settings = _app(
        tmp_path, llm_provider="openai_compatible", llm_model="m",
        llm_base_url=base + old, custom_api_key="k",
    )
    client.post(
        "/settings/ai",
        data={"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": base + new},
    )
    assert settings.custom_api_key == "k"
