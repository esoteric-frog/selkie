from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from selkie.db import get_connection, get_master_profile
from selkie.models import ExperienceItem, JobRecord, MasterProfile
from selkie.services.applier import run_assisted_fill
from selkie.services.resume import (
    _deterministic_tailor,
    build_rendercv_yaml,
    save_edited_resume_draft,
)
from tests.test_apply_findings_round5 import _add_job, _make_client

_JOB = JobRecord(title="Clerk", company="Acme", description="Full time position, 40 hours per week. macros")


def _fill(tmp_path: Path, body: str, answers: list | None = None):
    page = tmp_path / "form.html"
    page.write_text(f"<!doctype html><form>{body}</form>", encoding="utf-8")
    profile = MasterProfile(full_name="Jane Doe", email="jane@x.com", phone="(555) 123-4567")
    return run_assisted_fill(page.as_uri(), profile, None, answers=answers, headless=True)


def test_empty_profile_gets_blank_answers() -> None:
    answers = _deterministic_tailor(_JOB, MasterProfile())[2]
    assert len(answers) == 3
    assert [a.answer for a in answers] == ["", "", ""]


def test_answers_use_only_the_facts_given() -> None:
    skills = _deterministic_tailor(_JOB, MasterProfile(skills=["macros"]))[2]
    work = _deterministic_tailor(
        _JOB, MasterProfile(experience=[ExperienceItem(company="Initech", title="Typist")])
    )[2]
    for answer in (skills[0], skills[2], work[0], work[2]):
        assert answer.answer and "documented" not in answer.answer and "academic" not in answer.answer
    assert "Typist at Initech" in work[2].answer


def test_availability_is_not_typed_into_a_cover_letter_box(tmp_path: Path) -> None:
    result = _fill(
        tmp_path,
        '<label>Cover letter<textarea name="cover"></textarea></label>',
        answers=[
            {"question": "Why are you interested in this role?", "answer": ""},
            {"question": "What is your schedule and availability?", "answer": "Weekends"},
        ],
    )
    assert result.status == "paused_for_review", result.message
    assert result.filled_fields == []


@pytest.mark.parametrize(
    "field",
    [
        '<label>Phone Type<input name="f"></label>',
        '<input name="phoneType">',
        '<label>Enter verification code sent to your email<input name="f"></label>',
        '<label>Event name<input name="f"></label>',
    ],
)
def test_fill_leaves_other_boxes_empty(tmp_path: Path, field: str) -> None:
    result = _fill(tmp_path, field)
    assert result.status == "paused_for_review", result.message
    assert result.filled_fields == []


def test_skills_with_commas_in_brackets_stay_together(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/profile", data={"skills": "Excel (pivot tables, macros), Python"})
    assert get_master_profile(get_connection(settings.db_path)).skills == [
        "Excel (pivot tables, macros)",
        "Python",
    ]


def test_bad_email_is_reported_on_save(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    response = client.post("/profile", data={"email": "jane@gmail"}, follow_redirects=False)
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert "email" in query["notice"][0].lower()
    assert query["notice_type"] != ["pass"]


def test_pdf_keeps_the_country_code() -> None:
    document = yaml.safe_load(build_rendercv_yaml(MasterProfile(full_name="Jane", phone="+44 20 7946 0958"), {}))
    assert document["design"]["header"]["connections"]["phone_number_format"] == "international"


@pytest.mark.parametrize("blank", ["{}", "cv: {}", "cv:\n  name: Jane\n  sections: {Summary: []}\n", "just words"])
def test_blank_resume_edit_is_refused(tmp_path: Path, blank: str) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    conn = get_connection(settings.db_path)
    with conn:
        conn.execute(
            "INSERT INTO resume_drafts (job_id, rendercv_yaml, source_trace_json, answers_json, created_at)"
            " VALUES (?, ?, '[]', '[]', '2026-01-01')",
            (job_id, yaml.safe_dump({"cv": {"name": "Jane"}})),
        )
    with pytest.raises((ValueError, RuntimeError), match="no resume|could not make"):
        save_edited_resume_draft(conn, job_id, blank, tmp_path / "out")
