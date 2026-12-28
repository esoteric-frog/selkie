"""Setup tester findings, round 11."""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_jobs_findings import _browser_page
from test_tester_findings import _live
from test_web_app import _make_client


def test_the_cursor_follows_each_setup_step(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/welcome")
        page.fill("#home_address", "Austin")
        page.keyboard.press("Enter")
        expect(page.locator("#search_terms")).to_be_focused()
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type("library")
        expect(page.locator("#search_terms")).to_have_value("library")
        page.keyboard.press("Enter")
        expect(page.locator("#blocked_titles")).to_be_focused()
        page.click("#step-back")
        expect(page.locator("#search_terms")).to_be_focused()
        page.click("#step-next")
        expect(page.locator("#blocked_titles")).to_be_focused()
