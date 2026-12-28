from pathlib import Path

import pytest

from selkie.models import ExperienceItem, MasterProfile, ProjectItem
from selkie.services.applier import run_assisted_fill
from tests.test_resume_plain_text import _typst_source

_QUOTE_LINKS = [
    '[a](") [b](#{6*7*191}) [c](")',
    '[r]: x")#{6*7*191}("\n[a][r]',
    '<<a "x"@y.com>>',
    '<a "x" @y.com>',
]


@pytest.mark.parametrize("words", _QUOTE_LINKS)
def test_written_words_never_become_a_link(tmp_path: Path, words: str) -> None:
    source = _typst_source(tmp_path, MasterProfile(full_name="Jane"), {"summary": words})
    assert "#link(" not in source


def test_dict_highlight_keeps_no_link(tmp_path: Path) -> None:
    profile = MasterProfile(full_name="Jane", experience=[ExperienceItem(id="exp-1", company="Acme", title="Dev")])
    overrides = {"experience": [{"source_id": "exp-1", "highlights": [{"url": '[a](x")'}]}]}
    assert "#link(" not in _typst_source(tmp_path, profile, overrides)


def test_project_url_cannot_leave_its_string(tmp_path: Path) -> None:
    project = ProjectItem(id="proj-1", name="P", url='https://example.com/a"b')
    source = _typst_source(tmp_path, MasterProfile(full_name="Jane", projects=[project]), {})
    assert 'a"b' not in source
    assert '#link("https://example.com/a%22b")' in source


@pytest.mark.parametrize(
    "cover",
    [
        '<div style="position:absolute;inset:0;background:#fff;pointer-events:none"></div>',
        "<style>.f::after{content:'';position:absolute;inset:0;background:#fff;pointer-events:none}</style>",
    ],
)
def test_phone_box_under_a_click_through_cover_stays_empty(tmp_path: Path, cover: str) -> None:
    page = tmp_path / "form.html"
    page.write_text(
        '<!doctype html><form><input name="full_name">'
        f'<div class="f" style="position:relative;width:250px"><input name="phone">{cover}</div></form>',
        encoding="utf-8",
    )
    result = run_assisted_fill(
        page.as_uri(), MasterProfile(full_name="Jane Doe", phone="(555) 123-4567"), None, headless=True
    )
    assert result.filled_fields == ["full_name"]


def test_see_through_click_through_layer_still_fills(tmp_path: Path) -> None:
    page = tmp_path / "form.html"
    page.write_text(
        '<!doctype html><form><div style="position:relative;width:250px"><input name="phone">'
        '<div style="position:absolute;inset:0;pointer-events:none"></div></div></form>',
        encoding="utf-8",
    )
    result = run_assisted_fill(
        page.as_uri(), MasterProfile(full_name="Jane Doe", phone="(555) 123-4567"), None, headless=True
    )
    assert result.filled_fields == ["phone"]
