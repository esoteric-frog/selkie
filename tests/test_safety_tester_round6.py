"""Safety behavior: covered boxes stay empty, changed map files do not run, odd addresses are 404."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from selkie.config import Settings
from selkie.main import create_app
from selkie.models import MasterProfile
from selkie.services.applier import run_assisted_fill


def _client(tmp_path: Path) -> TestClient:
    settings = Settings(data_dir=tmp_path, db_path=tmp_path / "selkie.db")
    return TestClient(create_app(settings), raise_server_exceptions=False)


@pytest.mark.parametrize(
    "cover",
    [
        '<label for="p" style="position:absolute;inset:0;background:#fff">Phone</label>',
        '<label for="p" style="position:absolute;inset:0"><span style="display:block;'
        'width:100%;height:100%;background:#fff"></span></label>',
        '<label for="p" class="cover"></label>'
        '<style>.cover::after{content:"";position:absolute;inset:0;background:#fff}</style>',
    ],
)
def test_assisted_fill_skips_a_box_covered_by_its_own_label(tmp_path: Path, cover: str) -> None:
    form = tmp_path / "apply.html"
    form.write_text(
        '<form><input name="full_name">'
        f'<div style="position:relative;width:max-content"><input id="p" name="phone">{cover}</div></form>'
    )
    result = run_assisted_fill(
        form.as_uri(), MasterProfile(full_name="Jo Test", phone="555"), None, headless=True
    )
    assert result.filled_fields == ["full_name"]


def test_a_changed_map_script_does_not_run(tmp_path: Path) -> None:
    html = _client(tmp_path).get("/profile").text

    def serve(route) -> None:
        url = route.request.url
        if url == "http://selkie.test/profile":
            route.fulfill(body=html, content_type="text/html")
        elif url.startswith("https://unpkg.com/"):
            route.fulfill(
                body="window.pwned = 1",
                content_type="application/javascript" if url.endswith(".js") else "text/css",
                headers={"Access-Control-Allow-Origin": "*"},
            )
        else:
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto("http://selkie.test/profile")
        pwned = page.evaluate("window.pwned || null")
        browser.close()
    assert pwned is None


@pytest.mark.parametrize(
    "address",
    [
        f"{root}{name}"
        for root in ("/files/resumes/", "/static/")
        for name in ("%00", "a" * 300, "/".join(["a" * 200] * 8))
    ],
)
def test_odd_file_address_is_not_found(tmp_path: Path, address: str) -> None:
    assert _client(tmp_path).get(address).status_code == 404
