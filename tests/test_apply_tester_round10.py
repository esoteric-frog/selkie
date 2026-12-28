import re
from pathlib import Path

import pytest

from selkie.db import get_connection, get_master_profile, init_db
from selkie.models import MasterProfile
from selkie.routes.profile import save_profile_core
from selkie.services.applier import AssistedApplyResult, run_assisted_fill
from selkie.services.resume import build_rendercv_yaml, compile_rendercv_pdf

_PROFILE = MasterProfile(full_name="Jane Doe", email="jane@x.com", phone="(555) 123-4567")


def _fill(tmp_path: Path, body: str) -> AssistedApplyResult:
    page = tmp_path / "form.html"
    page.write_text(f"<!doctype html><form>{body}</form>", encoding="utf-8")
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF-1.4")
    result = run_assisted_fill(page.as_uri(), _PROFILE, resume, headless=True)
    assert result.status == "paused_for_review", result.message
    return result


@pytest.mark.parametrize(
    "label",
    [
        "Next of kin name", "Next of kin phone", "Partner's email", "Landlord name",
        "Name of your current boss", "Bank name", "Language name", "Award name", "Skill name",
        "Domain name", "Name of your bank",
    ],
)
def test_other_boxes_stay_empty(tmp_path: Path, label: str) -> None:
    assert _fill(tmp_path, f'<label>{label}<input name="f"></label>').filled_fields == []


@pytest.mark.parametrize(
    "field",
    [
        '<label>Name<input name="f" placeholder="Jane Smith"></label>',
        '<label>Full legal name *<input name="f"></label>',
        '<label>Please enter your name<input name="f"></label>',
        '<input name="job_application[name]">',
        '<input name="_systemfield_name">',
        '<label>Name of applicant<input name="f"></label>',
    ],
)
def test_my_name_boxes_still_fill(tmp_path: Path, field: str) -> None:
    assert len(_fill(tmp_path, field).filled_fields) == 1


@pytest.mark.parametrize(
    "box",
    [
        '<input type="file" name="coverLetter">',
        '<input type="file" name="avatar">',
        '<label>Headshot<input type="file" name="f"></label>',
        '<label>ID document<input type="file" name="f"></label>',
    ],
)
def test_resume_stays_out_of_other_file_boxes(tmp_path: Path, box: str) -> None:
    assert not _fill(tmp_path, box).uploaded_resume


@pytest.mark.parametrize(
    "box",
    [
        '<input type="file">',
        '<input type="file" name="file">',
        '<label>Attach your file<input type="file" name="attachment"></label>',
        '<label>Résumé<input type="file" name="f"></label>',
        '<input type="file" name="uploadCV">',
        '<label>Upload CV<input type="file" name="f"></label>',
    ],
)
def test_resume_still_attaches(tmp_path: Path, box: str) -> None:
    assert _fill(tmp_path, box).uploaded_resume


def test_stars_in_skills_are_printed(tmp_path: Path) -> None:
    profile = MasterProfile(full_name="Jane *Doe", skills=["C*", "F#", "A* search"])
    compile_rendercv_pdf(build_rendercv_yaml(profile, {}), tmp_path, "r")
    source = next((tmp_path / "r_build").rglob("*.typ")).read_text(encoding="utf-8")
    shown = re.sub(r"\\\*|#sym\.ast\.basic;?", "*", source).replace("\u2060", "")
    for text in ("C*", "A* search", "Jane *Doe"):
        assert text in shown
    skills_line = next(line for line in shown.splitlines() if "search" in line)
    assert r"F\#, A* search" in skills_line and "#emph" not in skills_line
    assert "\\\\*" not in source


@pytest.mark.parametrize(
    ("typed", "saved"),
    [
        ("Python, Excel, Smile :)", ["Python", "Excel", "Smile :)"]),
        ("Excel, Word, 1) Typing", ["Excel", "Word", "1) Typing"]),
        ("Excel (pivot tables, macros), Word", ["Excel (pivot tables, macros)", "Word"]),
    ],
)
def test_skills_with_one_bracket_stay_separate(tmp_path: Path, typed: str, saved: list[str]) -> None:
    init_db(tmp_path / "s.db")
    conn = get_connection(tmp_path / "s.db")
    save_profile_core("", "", "", "", "", typed, "", "", conn)
    assert get_master_profile(conn).skills == saved
