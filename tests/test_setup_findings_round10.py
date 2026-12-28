"""Setup tester findings, round 10."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.main import create_app
from selkie.models import is_web_url


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, llm_provider="none", _env_file=None)
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.mark.parametrize(
    ("low", "high"),
    [("min_drive_minutes", "max_drive_minutes"), ("min_hours_per_week", "max_hours_per_week")],
)
def test_a_refused_save_keeps_the_typing_and_stores_nothing(
    client: TestClient, low: str, high: str
) -> None:
    response = client.post(
        "/settings/preferences",
        data={"search_terms": "beekeeper", low: "90", high: "60"},
    )
    assert "Not saved" in response.text
    assert 'value="beekeeper"' in response.text
    assert 'value="90' in response.text
    assert "data-unsaved>" in response.text
    assert "data-unsaved>" not in client.get("/settings").text
    assert "beekeeper" not in client.get("/settings").text


@pytest.mark.parametrize(
    ("page", "names"),
    [
        (
            "/settings",
            (
                "min_drive_minutes", "max_drive_minutes", "min_hourly_pay",
                "full_time_min_hourly_pay", "min_monthly_take_home", "min_hours_per_week",
                "max_hours_per_week", "effective_tax_rate", "rank_pay_weight",
                "rank_enjoy_weight", "rank_commute_weight", "weight_take_home_pay",
                "weight_enjoyability", "weight_travel_distance", "weight_privacy_odds",
                "weight_networking",
            ),
        ),
        ("/welcome", ("max_drive_minutes", "min_hourly_pay", "full_time_min_hourly_pay")),
    ],
)
def test_the_browser_refuses_an_emptied_number_box(
    client: TestClient, page: str, names: tuple[str, ...]
) -> None:
    html = client.get(page).text
    for name in names:
        tag = re.search(rf'<input[^>]*\bname="{name}"[^>]*>', html)
        assert tag and re.search(r"\srequired\b", tag.group()), name


@pytest.mark.parametrize("url", ["http://exa mple.com", "https://exa\u00a0mple.com/x"])
def test_a_link_with_a_space_in_the_site_name_is_refused(client: TestClient, url: str) -> None:
    response = client.post("/jobs/add", data={"url": url, "title": "Clerk"})
    assert "Added" not in response.text
    assert "Job link must be a website" in response.text


def test_a_space_after_the_site_name_is_still_a_link() -> None:
    assert is_web_url("https://example.com/jobs/a b")
