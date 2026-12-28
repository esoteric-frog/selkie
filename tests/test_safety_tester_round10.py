import subprocess
from pathlib import Path
from typing import Any

import pytest

from selkie.config import Settings
from selkie.llm.client import LLMClient
from selkie.models import MasterProfile
from selkie.services.applier import run_assisted_fill


def _command(monkeypatch: pytest.MonkeyPatch, provider: str) -> list[str]:
    seen: list[str] = []

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        seen.extend(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("selkie.llm.client.subprocess.run", fake_run)
    LLMClient(Settings(_env_file=None, llm_provider=provider)).complete_json("s", "u")
    return seen


def test_claude_gets_no_add_on_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "--strict-mcp-config" in _command(monkeypatch, "claude_cli")


def test_codex_gets_no_user_tools_shell_or_web(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = _command(monkeypatch, "codex_cli")
    assert "--ignore-user-config" in cmd
    for setting in ("features.shell_tool=false", "features.apps=false", 'web_search="disabled"'):
        assert setting in cmd


def test_antigravity_is_denied_every_tool_that_reaches_out(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = _command(monkeypatch, "agy_cli")
    denied = cmd[cmd.index("--settings") + 1]
    for rule in ("mcp(*)", "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)"):
        assert rule in denied


@pytest.mark.parametrize(
    "cover",
    [
        "width:1px;height:1px;left:-600px;top:0;box-shadow:600px 0 0 300px #fff",
        "width:250px;height:40px;left:0;top:-300px;filter:drop-shadow(0 300px 0 #fff)",
    ],
)
def test_phone_box_under_a_shadow_stays_empty(tmp_path: Path, cover: str) -> None:
    page = tmp_path / "form.html"
    page.write_text(
        '<!doctype html><body style="margin:0;padding:100px 700px"><form><input name="full_name">'
        '<div style="height:400px"></div><div style="position:relative;width:250px"><input name="phone">'
        f'<div style="position:absolute;background:#fff;pointer-events:none;{cover}"></div></div></form>',
        encoding="utf-8",
    )
    result = run_assisted_fill(
        page.as_uri(), MasterProfile(full_name="Jane Doe", phone="(555) 123-4567"), None, headless=True
    )
    assert result.filled_fields == ["full_name"]


@pytest.mark.parametrize(
    "look",
    ["box-shadow:inset 0 0 0 100px #fff", "background:#000;color:#fff;transition:background 5s"],
)
def test_styled_box_the_user_can_see_still_fills(tmp_path: Path, look: str) -> None:
    page = tmp_path / "form.html"
    page.write_text(f'<!doctype html><form><input name="phone" style="{look}"></form>', encoding="utf-8")
    result = run_assisted_fill(
        page.as_uri(), MasterProfile(full_name="Jane Doe", phone="(555) 123-4567"), None, headless=True
    )
    assert result.filled_fields == ["phone"]
