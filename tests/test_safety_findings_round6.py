"""Safety behavior: the API description loads, and broken addresses are refused cleanly."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.main import create_app


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(data_dir=tmp_path, db_path=tmp_path / "selkie.db")
    return TestClient(create_app(settings), raise_server_exceptions=False)


def test_api_description_loads_and_requires_every_score(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.get("/openapi.json")

    assert response.status_code == 200
    spec = response.json()
    body = spec["paths"]["/jobs/{job_id}/scores"]["post"]["requestBody"]
    name = body["content"]["application/x-www-form-urlencoded"]["schema"]["$ref"].rsplit("/", 1)[1]
    scores = {"take_home_pay", "enjoyability", "travel_distance", "privacy_odds", "networking"}
    assert scores <= set(spec["components"]["schemas"][name]["required"])


@pytest.mark.parametrize("host", ["[::1", "::1]", "[not-an-address]"])
def test_broken_host_is_a_bad_request(tmp_path: Path, host: str) -> None:
    assert _client(tmp_path).get("/", headers={"Host": host}).status_code == 400


def test_broken_origin_is_blocked(tmp_path: Path) -> None:
    response = _client(tmp_path).post("/jobs/1/status", headers={"Origin": "http://[::1"})

    assert response.status_code == 403
