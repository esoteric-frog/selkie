from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.main import create_app
from selkie.routes.deps import MAX_NUMBER


@pytest.fixture
def client(tmp_path: Path):
    settings = Settings(
        _env_file=None, db_path=tmp_path / "selkie.db", data_dir=tmp_path / "data",
        llm_provider="none",
    )
    with TestClient(create_app(settings)) as client:
        yield client


def number_boxes(html: str) -> dict[str, dict]:
    boxes: dict[str, dict] = {}

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "input" and attrs.get("type") == "number" and "name" in attrs:
                boxes[attrs["name"]] = attrs

    Parser().feed(html)
    return boxes


def test_avoid_zone_form_can_be_sent_with_only_an_address(client) -> None:
    boxes = number_boxes(client.get("/settings").text)
    assert "required" not in boxes["lat"]
    assert "required" not in boxes["lng"]


@pytest.mark.parametrize("page", ["/welcome", "/settings"])
def test_browser_stops_a_number_the_server_would_refuse(client, page: str) -> None:
    boxes = number_boxes(client.get(page).text)
    assert boxes
    for name, attrs in boxes.items():
        assert "max" in attrs, name
        assert float(attrs["max"]) <= MAX_NUMBER, name


def test_avoid_zone_is_added_from_an_address_alone(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "selkie.routes.settings.geocode_address", lambda conn, address: (30.26, -97.74, address)
    )
    data = {"name": "Gym", "address": "1100 Congress Ave", "lat": "", "lng": ""}
    assert "Added avoid zone" in client.post("/settings/avoid-zones", data=data).text
