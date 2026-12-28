"""Behavior tests for the sixth setup tester report: lost typing, wrapped numbers, missing pages."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from test_jobs_scan_add_findings import _browser_page, _live
from test_web_app import _make_client


@pytest.mark.parametrize(
    ("path", "typed", "fill", "button"),
    [
        ("/settings", "#search_terms", {}, "button:has-text('Sales')"),
        ("/settings", "#search_terms", {"#blocked_words": "cashier"}, "button:text-is('Block')"),
        ("/settings", "#search_terms",
         {"#zone-name": "Gym", "#zone-lat": "30", "#zone-lng": "-97"},
         "button:has-text('Add avoid zone')"),
        ("/profile", "#summary", {"#exp-company": "Acme", "#exp-title": "Clerk"},
         "button:has-text('Add experience')"),
    ],
)
def test_other_form_asks_before_it_drops_typing(tmp_path: Path, path, typed, fill, button) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}{path}")
        page.fill(typed, "my new words")
        for box, text in fill.items():
            page.fill(box, text)
        asked: list[str] = []
        page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        page.click(button)
        page.wait_for_timeout(500)
        assert asked
        assert page.input_value(typed) == "my new words"
        page.once("dialog", lambda d: d.accept())
        with page.expect_navigation():
            page.click(button)


def test_no_question_when_only_the_sent_form_changed(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.goto(f"{base}/profile")
        page.fill("#summary", "my new words")
        asked: list[str] = []
        page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        with page.expect_navigation():
            page.click("button:has-text('Save master profile')")
        assert not asked
        assert page.input_value("#summary") == "my new words"


def test_compare_numbers_stay_on_one_line_on_a_phone(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    client.post("/jobs/seed-sample")
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{base}/compare")
        lines = page.eval_on_selector_all(
            "td.col-num",
            """cells => cells.map(c => {
                const range = document.createRange();
                range.selectNodeContents(c);
                return new Set([...range.getClientRects()]
                    .filter(r => r.width).map(r => Math.round((r.top + r.bottom) / 20))).size;
            })""",
        )
        assert lines
        assert max(lines) == 1


def test_missing_job_page_has_a_menu(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    response = client.get("/jobs/999999", headers={"accept": "text/html"})
    assert response.status_code == 404
    assert "Job not found" in response.text
    assert 'href="/settings"' in response.text
    assert client.get("/jobs/999999").json() == {"detail": "Job not found"}
