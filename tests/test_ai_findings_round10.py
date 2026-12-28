"""Tenth round of AI tester findings."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from selkie.llm.client import LLMClient
from selkie.services.gmail import GmailThreadRecord, _generate_reply_content
from test_ai_failures import _add_job, _app, _jobs, _vendor
from test_ai_findings_round5 import _fake_cli, _says
from test_ai_tester_findings import _location

_KEY = {"llm_provider": "openai", "openai_api_key": "k"}
_OTHER = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "http://127.0.0.1:9/v1"}


def test_question_objects_are_refused_not_shown_as_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vendor(monkeypatch, _says({"role_questions": [{"question": "What shifts are open?"}]}))
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    job_id = _jobs(settings)[0].id
    response = client.post(f"/jobs/{job_id}/interview-prep")
    assert "AI" in _location(response) and "read" in _location(response)
    page = client.get(f"/jobs/{job_id}").text
    assert "&#39;question&#39;" not in page and "{'question'" not in page


@pytest.mark.parametrize(
    ("value", "saved"),
    [
        ([{"r": "Python"}], "Python"),
        (["Python", "SQL"], "Python, SQL"),
        ({"required": ["Python"]}, "Python"),
        ("Python", "Python"),
    ],
)
def test_job_requirements_are_saved_as_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object, saved: str
) -> None:
    _vendor(monkeypatch, _says({"ai_day_to_day": ["Filing."], "ai_requirements": value, "ai_fit_score": 7}))
    client, settings = _app(tmp_path, **_KEY)
    _add_job(client)
    job = _jobs(settings)[0]
    assert job.ai_requirements == saved
    assert job.ai_day_to_day == "Filing."


@pytest.mark.parametrize("url", ["https://a b.com/v1", "https://ab.com/v 1"])
def test_web_address_with_a_space_changes_nothing(tmp_path: Path, url: str) -> None:
    client, settings = _app(tmp_path, **_OTHER, custom_api_key="k")
    response = client.post(
        "/settings/ai",
        data={"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": url},
    )
    assert "web address is not correct" in _location(response)
    assert settings.llm_base_url == _OTHER["llm_base_url"]
    assert settings.custom_api_key == "k"


def test_account_sign_in_error_names_no_web_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cli(tmp_path, monkeypatch, "echo hello")
    client, _ = _app(tmp_path, llm_provider="claude_cli")
    notice = _location(client.post("/settings/ai/test"))
    assert "could not read" in notice
    assert "web address" not in notice


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_fixed_address_services_name_no_web_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    _vendor(monkeypatch, lambda: httpx.Response(200, text="hello"))
    client, _ = _app(tmp_path, llm_provider=provider, **{f"{provider}_api_key": "k"})
    assert "web address" not in _location(client.post("/settings/ai/test"))


def test_other_still_names_the_web_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _vendor(monkeypatch, lambda: httpx.Response(200, text="hello"))
    client, _ = _app(tmp_path, **_OTHER)
    assert "web address" in _location(client.post("/settings/ai/test"))


def test_email_reply_that_is_not_words_is_not_saved_as_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _vendor(monkeypatch, _says({"subject": "Re: Hi", "body": {"text": "Hello"}}))
    _, settings = _app(tmp_path, **_KEY)
    client = LLMClient(settings)
    thread = GmailThreadRecord(
        gmail_thread_id="t", sender="a@b.com", subject="Hi", snippet="Hi", classification="follow_up"
    )
    _, body = _generate_reply_content(thread, None, None, "", "", client)
    assert "{" not in body
    assert client.last_error
