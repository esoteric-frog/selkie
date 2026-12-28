"""Safety behavior: hostile job text, framing, hidden form boxes, installer retry."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from selkie.config import Settings
from selkie.db import get_connection, get_user_preferences, update_user_preferences, upsert_job
from selkie.main import create_app
from selkie.models import JobRecord, JobStatus, MasterProfile
from selkie.services.applier import run_assisted_fill

ROOT = Path(__file__).resolve().parents[1]
EVIL = '<img src=x onerror="window.pwned=1">'


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        llm_provider="anthropic",
        db_path=tmp_path / "selkie.db",
        data_dir=tmp_path / "data",
    )


@pytest.fixture
def hostile_app(tmp_path: Path) -> Iterator[str]:
    """Serve the real app with one hostile queued job and one hostile approved job."""
    settings = _settings(tmp_path)
    app = create_app(settings)
    conn = get_connection(settings.db_path)
    prefs = get_user_preferences(conn)
    prefs.home_address, prefs.home_lat, prefs.home_lng = EVIL, 30.27, -97.74
    update_user_preferences(conn, prefs)
    for status in (JobStatus.QUEUED, JobStatus.READY_TO_SUBMIT):
        upsert_job(
            conn,
            JobRecord(
                external_id=f"t:{status.value}",
                title=f"Clerk {EVIL}",
                company=f"Co {EVIL}",
                lat=30.29,
                lng=-97.72,
                status=status,
            ),
        )
    conn.close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join()


@pytest.mark.parametrize(
    ("path", "action", "target", "box"),
    [
        ("/", "click", "path.leaflet-interactive >> nth=-1", ".leaflet-popup-content"),
        ("/rank", "hover", "#rank-svg-wrap svg g[tabindex]", "#rank-tooltip"),
    ],
)
def test_job_text_is_shown_as_text_not_run(
    hostile_app: str, path: str, action: str, target: str, box: str
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        context.add_cookies([{"name": "selkie_skip_welcome", "value": "1", "url": hostile_app}])
        page = context.new_page()
        page.goto(hostile_app + path, wait_until="load")
        getattr(page.locator(target).first, action)(force=True)
        text = page.locator(box).inner_text()
        page.wait_for_timeout(300)
        pwned = page.evaluate("window.pwned || null")
        browser.close()
    assert pwned is None
    assert EVIL in text


def test_pages_refuse_to_be_framed_by_other_sites(tmp_path: Path) -> None:
    client = TestClient(create_app(_settings(tmp_path)))
    headers = client.get("/settings").headers
    assert headers["x-frame-options"] == "SAMEORIGIN"
    assert headers["content-security-policy"] == "frame-ancestors 'self'"


def test_assisted_fill_skips_boxes_the_user_cannot_see(tmp_path: Path) -> None:
    form = tmp_path / "apply.html"
    form.write_text(
        '<form><input name="email" style="opacity:0;position:absolute;left:-9999px">'
        '<input name="phone" style="opacity:0">'
        '<input name="address" style="width:1px;height:1px">'
        '<div style="opacity:0"><textarea name="why"></textarea></div>'
        '<input name="city" style="position:absolute;left:-9999px">'
        '<input name="full_name"></form>'
    )
    result = run_assisted_fill(
        form.as_uri(),
        MasterProfile(full_name="Jo Test", email="jo@example.com", phone="555", location="1 Test St"),
        None,
        answers=[{"question": "Why?", "answer": "Because."}],
        headless=True,
    )
    assert result.filled_fields == ["full_name"]


@pytest.mark.skipif(os.name == "nt", reason="start.command is the Mac/Linux launcher")
def test_start_command_retries_a_failed_browser_install(tmp_path: Path) -> None:
    shutil.copy(ROOT / "start.command", tmp_path / "start.command")
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    stubs = {
        "selkie": "echo started",
        "pip": "exit 0",
        "python": 'if [ -f offline ]; then exit 1; fi; echo "$*" >> installs',
    }
    fake_path = tmp_path / "fakebin"
    fake_path.mkdir()
    # Stand-in for the system Python: "-m venv" keeps the stub venv in place.
    for directory, name, body in [(bin_dir, n, b) for n, b in stubs.items()] + [
        (fake_path, n, "exit 0") for n in ("python3", "python3.11", "python3.12", "python3.13")
    ]:
        stub = directory / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_path}{os.pathsep}{os.environ['PATH']}"}

    def start() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(tmp_path / "start.command")], env=env, capture_output=True, text=True
        )

    (tmp_path / "offline").touch()
    assert start().returncode != 0
    (tmp_path / "offline").unlink()
    assert "started" in start().stdout
    assert "playwright install chromium" in (tmp_path / "installs").read_text()
    assert "started" in start().stdout
    assert len((tmp_path / "installs").read_text().splitlines()) == 1


def test_private_planning_notes_are_not_published() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "docs/superpowers"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert tracked.stdout == ""


@pytest.mark.parametrize(
    "hidden",
    [
        '<input name="phone" style="position:absolute;left:99999px">',
        '<div style="height:0;overflow:hidden"><input name="phone"></div>',
        '<div style="width:100px;overflow:hidden;white-space:nowrap">'
        '<span style="display:inline-block;width:500px"></span><input name="phone"></div>',
        '<div style="clip-path:inset(100%)"><input name="phone"></div>',
        '<input name="phone" style="clip-path:inset(100%)">',
        '<div style="position:relative"><input name="phone">'
        '<div style="position:absolute;inset:0;background:#fff"></div></div>',
    ],
)
def test_assisted_fill_skips_boxes_hidden_by_layout(tmp_path: Path, hidden: str) -> None:
    form = tmp_path / "apply.html"
    form.write_text(f'<form><input name="full_name">{hidden}</form>')
    result = run_assisted_fill(
        form.as_uri(), MasterProfile(full_name="Jo Test", phone="555"), None, headless=True
    )
    assert result.filled_fields == ["full_name"]


def test_assisted_fill_reaches_boxes_the_user_can_scroll_to(tmp_path: Path) -> None:
    form = tmp_path / "apply.html"
    form.write_text(
        '<form><div style="height:3000px"></div><input name="full_name">'
        '<div style="height:100px;overflow:auto"><div style="height:500px"></div>'
        '<input name="phone"></div>'
        '<label style="display:block;position:relative"><input name="email">'
        '<span style="position:absolute;inset:0">Email</span></label></form>'
    )
    result = run_assisted_fill(
        form.as_uri(),
        MasterProfile(full_name="Jo Test", email="jo@example.com", phone="555"),
        None,
        headless=True,
    )
    assert result.filled_fields == ["full_name", "phone", "email"]


@pytest.mark.skipif(os.name == "nt", reason="start.command is the Mac/Linux launcher")
def test_start_command_rebuilds_setup_after_the_folder_moves(tmp_path: Path) -> None:
    fake_path = tmp_path / "fakebin"
    fake_path.mkdir()
    # Stand-in for the system Python: "-m venv" writes tools tied to the folder's current path.
    system_python = fake_path / "python3.13"
    system_python.write_text(
        "#!/bin/sh\n"
        '[ "$1" = -m ] || exit 0\n'
        'mkdir -p .venv/bin\n'
        'for tool in python pip selkie; do\n'
        '  printf \'#!/bin/sh\\n[ "$(pwd -P)" = "%s" ] || exit 126\\necho started\\n\' '
        '"$(pwd -P)" > .venv/bin/$tool\n'
        '  chmod +x .venv/bin/$tool\n'
        "done\n"
    )
    system_python.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_path}{os.pathsep}{os.environ['PATH']}"}
    old = tmp_path / "old"
    old.mkdir()
    shutil.copy(ROOT / "start.command", old / "start.command")

    def start(folder: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(folder / "start.command")], env=env, capture_output=True, text=True
        )

    assert "started" in start(old).stdout
    moved = old.rename(tmp_path / "moved")
    again = start(moved)
    assert again.returncode == 0, again.stderr
    assert "started" in again.stdout


@pytest.mark.parametrize("start", ["$1", "$20 per", "$20 -", "20"])
def test_job_text_with_long_blank_runs_saves_fast(tmp_path: Path, start: str) -> None:
    client = TestClient(create_app(_settings(tmp_path)))
    began = time.monotonic()
    response = client.post(
        "/jobs/add",
        data={
            "url": "https://example.com/j",
            "title": "Clerk",
            "description": start + " " * 40_000 + "x",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert time.monotonic() - began < 5


def test_only_selkie_can_write_its_messages(tmp_path: Path) -> None:
    client = TestClient(create_app(_settings(tmp_path)))
    forged = "Your AI key expired"
    assert forged not in client.get("/settings", params={"notice": forged}).text
    real = client.post("/settings/avoid-zones", data={"name": " "}, follow_redirects=False)
    location = real.headers["location"]
    assert "An avoid zone name is necessary." in client.get(location).text
    changed = location.replace("necessary", "expired")
    assert "An avoid zone name is expired." not in client.get(changed).text


@pytest.mark.parametrize(
    "hidden",
    [
        '<input name="phone" style="filter:opacity(0)">',
        '<div style="filter:opacity(0%)"><input name="phone"></div>',
        '<input name="phone" style="mask-image:linear-gradient(transparent,transparent)">',
        '<input name="phone" style="-webkit-mask-image:linear-gradient(transparent,transparent)">',
        '<input name="phone" style="color:white;background:white;border:0">',
        '<div style="background:#fff"><input name="phone" '
        'style="color:#fff;background:transparent;border-color:#fff"></div>',
        '<input name="phone" style="color:transparent">',
    ],
)
def test_assisted_fill_skips_hidden_looks(tmp_path: Path, hidden: str) -> None:
    form = tmp_path / "apply.html"
    form.write_text(
        f"<form>{hidden}"
        '<div style="background:#111"><input name="full_name" '
        'style="color:#fff;background:transparent"></div></form>'
    )
    result = run_assisted_fill(
        form.as_uri(),
        MasterProfile(full_name="Jo Test", email="jo@example.com", phone="555"),
        None,
        headless=True,
    )
    assert result.filled_fields == ["full_name"]
