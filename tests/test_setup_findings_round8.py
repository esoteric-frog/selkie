"""Setup tester findings, round 8."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.main import create_app


def _client(tmp_path: Path, **ai: str) -> TestClient:
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, _env_file=None, **ai)
    client = TestClient(create_app(settings))
    client.cookies.set("selkie_skip_welcome", "1")
    return client


@pytest.mark.parametrize(
    ("ai", "says_off"),
    [({"llm_provider": "none"}, True), ({"llm_provider": "openai", "openai_api_key": "sk-fake-test"}, False)],
)
def test_setup_says_ai_is_off_only_when_it_is(tmp_path: Path, ai: dict[str, str], says_off: bool) -> None:
    with _client(tmp_path, **ai) as client:
        assert ("AI is off" in client.get("/welcome").text) is says_off


def test_job_page_does_not_mark_compare_in_the_menu(tmp_path: Path) -> None:
    with _client(tmp_path, llm_provider="none") as client:
        client.post("/jobs/add", data={"url": "https://example.com/n", "title": "Clerk"})
        page = client.get("/jobs/1").text
        assert "Clerk" in page
        assert "is-active" not in page
        assert "is-active" in client.get("/compare").text
