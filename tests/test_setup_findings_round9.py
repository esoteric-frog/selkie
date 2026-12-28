"""Setup tester findings, round 9."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.main import create_app
from selkie.routes import onboarding, settings as settings_routes

_PLACES = {"Austin, TX": (30.27, -97.74, "Austin"), "Seattle, WA": (47.61, -122.33, "Seattle")}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    for module in (onboarding, settings_routes):
        monkeypatch.setattr(module, "geocode_address", lambda conn, address: _PLACES.get(address))
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, llm_provider="none", _env_file=None)
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("save_path", "address", "stays"),
    [
        ("/welcome", "Seattle, WA", False),
        ("/settings/preferences", "Seattle, WA", False),
        ("/welcome", "Austin, TX", True),
        ("/settings/preferences", "Austin, TX", True),
    ],
)
def test_drive_times_do_not_survive_a_move(
    client: TestClient, save_path: str, address: str, stays: bool
) -> None:
    client.post("/welcome", data={"home_address": "Austin, TX"})
    client.post("/jobs/seed-sample")
    assert "22 min drive" in client.get("/jobs/1").text
    client.post(save_path, data={"home_address": address})
    assert ("22 min drive" in client.get("/jobs/1").text) is stays


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/welcome", {"home_address": "Austin, TX", "search_terms": "a" * 1_100_000}),
        ("/jobs/add", {"url": "https://example.com/x", "title": "Clerk", "description": "a" * 1_100_000}),
        ("/profile", {"summary": "a" * 1_100_000}),
    ],
)
def test_too_much_text_gets_a_plain_page_with_the_menu(
    client: TestClient, path: str, data: dict[str, str]
) -> None:
    response = client.post(
        path, data=data, files={"resume": ("", b"")}, headers={"accept": "text/html"}
    )
    assert response.status_code == 400
    assert "That text is too long." in response.text
    assert 'href="/settings"' in response.text


def test_triage_queue_opens_when_clicked_from_setup(client: TestClient) -> None:
    assert client.get("/", follow_redirects=False).headers["location"] == "/welcome"
    from_setup = client.get(
        "/", headers={"referer": "http://testserver/welcome?notice_key=x"}, follow_redirects=False
    )
    assert from_setup.status_code == 200
