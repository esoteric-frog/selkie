"""Setup tester findings, round 7."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Page, sync_playwright

from selkie.config import Settings
from selkie.db import get_connection, get_user_preferences
from selkie.main import create_app

_CSS = Path(__file__).resolve().parents[1] / "src" / "selkie" / "static" / "styles.css"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, llm_provider="none", _env_file=None)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        test_client.cookies.set("selkie_skip_welcome", "1")
        yield test_client


@pytest.fixture(scope="module")
def page() -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        tab = browser.new_page(viewport={"width": 375, "height": 700})
        tab.route("**/*", lambda route: route.abort())
        yield tab
        browser.close()


def _show(page: Page, html: str) -> None:
    page.set_content(html)
    page.add_style_tag(content=_CSS.read_text())


def test_spaces_only_job_title_stays_in_the_browser(client: TestClient, page: Page) -> None:
    _show(page, client.get("/").text)
    title_is_valid = "document.querySelector('#add-title').checkValidity()"
    page.evaluate("document.querySelector('#add-title').value = '   '")
    assert not page.evaluate(title_is_valid)
    page.evaluate("document.querySelector('#add-title').value = 'Clerk'")
    assert page.evaluate(title_is_valid)


@pytest.mark.parametrize("path", ["/settings/preferences", "/welcome"])
def test_short_form_drive_time_is_saved(client: TestClient, settings: Settings, path: str) -> None:
    response = client.post(
        path, data={"max_drive_minutes": "1e2", "home_address": " " if "settings" in path else "Austin"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = get_connection(settings.db_path)
    try:
        assert get_user_preferences(conn).max_drive_minutes == 100
    finally:
        conn.close()


def test_fractional_drive_time_is_still_refused(client: TestClient) -> None:
    response = client.post("/settings/preferences", data={"max_drive_minutes": "10.5"})
    assert response.status_code == 422


def test_long_job_title_does_not_widen_the_job_page(client: TestClient, page: Page) -> None:
    client.post("/jobs/add", data={"url": "https://example.com/w", "title": "W" * 400})
    _show(page, client.get("/jobs/1").text)
    assert page.evaluate("document.documentElement.scrollWidth") <= 375


def test_long_notice_keeps_the_close_button_on_screen(client: TestClient, page: Page) -> None:
    response = client.post(
        "/settings/avoid-zones", data={"name": "x" * 120, "lat": "10", "lng": "10", "radius_miles": "3"}
    )
    _show(page, response.text)
    box = page.locator("#selkie-toast-dismiss").bounding_box()
    assert box is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= 375
