"""Behavior tests for the eleventh jobs tester report: bonus as pay, cents with commas, Cancel on a filter."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from selkie.routes.triage import _parse_hourly_pay_from_description as parse
from test_jobs_findings import _browser_page
from test_tester_findings import _live
from test_web_app import _make_client


@pytest.mark.parametrize(
    "bonus",
    [
        "Earn a $12,000 annual bonus.",
        "$12,000 yearly performance bonus.",
        "$12,000/year sign-on bonus.",
        "Annual bonus of up to $12,000 per year.",
    ],
)
def test_a_bonus_is_not_the_pay(bonus: str) -> None:
    assert parse(f"{bonus} Pay is $22 per hour, 20 hours per week.") == (22.0, 22.0)


@pytest.mark.parametrize(
    ("text", "pay"),
    [
        ("Salary $45,000.00 - $55,000.00 per year.", (21.63, 26.44)),
        ("$52,000.00 annually", (25.0, 25.0)),
        ("$1,200.00 per week", (30.0, 30.0)),
    ],
)
def test_comma_amounts_with_cents(text: str, pay: tuple[float, float]) -> None:
    assert parse(text) == pay


@pytest.mark.parametrize("control", ["checkbox", "select"])
def test_cancel_puts_the_filter_back(tmp_path: Path, control: str) -> None:
    client, _ = _make_client(tmp_path)
    with _live(client.app) as base, sync_playwright() as pw:
        page = _browser_page(pw, base)
        asked: list[str] = []
        page.on("dialog", lambda d: (asked.append(d.message), d.dismiss()))
        page.goto(f"{base}/")
        page.click("text=Add a job you found")
        page.fill("#add-title", "Clerk")
        if control == "checkbox":
            box = page.locator("input[name=hide_unverified]")
            box.click()
            expect(box).not_to_be_checked()
        else:
            page.select_option("#sort-filter", "newest")
            expect(page.locator("#sort-filter")).to_have_value("fit")
        assert len(asked) == 1
        expect(page.locator("#add-title")).to_have_value("Clerk")
