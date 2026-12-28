"""Behavior tests for the fifth apply tester report: form fill, resume PDF, job scores."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from selkie.models import ExperienceItem, JobStatus, MasterProfile
from selkie.services.applier import run_assisted_fill
from selkie.services.resume import build_rendercv_yaml, compile_rendercv_pdf
from test_apply_report_findings import _box, _fill
from test_resume_and_applier import _FormCaptureServer, _sample_profile
from test_tester_findings import _REPORT, _add_job
from test_web_app import _make_client


def test_unrelated_questions_stay_empty() -> None:
    body = "".join(
        _box(label, key, "textarea")
        for key, label in (
            ("a", "List your salary history and hours"),
            ("b", "Why did you choose your last employer?"),
            ("c", "Describe any experience with conflict"),
        )
    )
    assert not any(_fill(body).values())


def test_birth_city_and_call_time_stay_empty() -> None:
    body = _box("City of birth", "born") + _box("When can we phone you?", "when") + _box("Phone", "phone")
    captured = _fill(body)
    assert not captured.get("born")
    assert not captured.get("when")
    assert captured.get("phone")


@pytest.mark.parametrize(
    ("full_name", "last"),
    [("Jane Marie Doe", "Doe"), ("Ludwig van Beethoven", "van Beethoven"), ("John Doe Jr.", "Doe")],
)
def test_last_name_box(full_name: str, last: str) -> None:
    profile = _sample_profile()
    profile.full_name = full_name
    server = _FormCaptureServer()
    server.routes["/apply"] = f"<!doctype html>{_REPORT}<form>{_box('Last Name', 'last')}</form>"
    server.start()
    try:
        run_assisted_fill(
            url=server.url("/apply"), profile=profile, resume_pdf_path=None, headless=True, keep_open_seconds=0.3
        )
    finally:
        server.stop()
    assert server.captured_fields.get("last") == last


def test_writing_sample_box_gets_no_resume(tmp_path: Path) -> None:
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF-1.4")
    server = _FormCaptureServer()
    server.routes["/apply"] = (
        '<!doctype html><form><label>Writing sample <input type="file" name="ws"></label></form>'
    )
    server.start()
    try:
        result = run_assisted_fill(
            url=server.url("/apply"),
            profile=_sample_profile(),
            resume_pdf_path=resume,
            headless=True,
            keep_open_seconds=0.3,
        )
    finally:
        server.stop()
    assert result.status == "paused_for_review", result.message
    assert not result.uploaded_resume


def _typst(tmp_path: Path, profile: MasterProfile) -> str:
    compile_rendercv_pdf(build_rendercv_yaml(profile, {}), tmp_path, "r")
    return next((tmp_path / "r_build").rglob("*.typ")).read_text(encoding="utf-8")


def _job(**fields: object) -> ExperienceItem:
    return ExperienceItem(id="exp-1", company="Acme", title="Clerk", **fields)  # type: ignore[arg-type]


def test_line_start_marks_stay_plain_bullets(tmp_path: Path) -> None:
    profile = MasterProfile(
        full_name="Jane",
        summary="= summary words",
        experience=[_job(highlights=["- dash", "= heading", "+ plus", "1. first"])],
    )
    lines = [line.strip() for line in _typst(tmp_path, profile).splitlines()]
    for wanted in ("summary words", "- dash", "- heading", "- plus"):
        assert wanted in lines
    assert not any(line.startswith(("- 1.", "- -", "= heading", "+ plus", "= summary")) for line in lines)


def test_email_in_angle_brackets_shows_the_address(tmp_path: Path) -> None:
    profile = MasterProfile(full_name="Jane", experience=[_job(highlights=["Wrote to <jane@x.com> daily"])])
    source = _typst(tmp_path, profile)
    assert "&#" not in source and "\\#106;" not in source
    assert "jane\\@x.com" in source or "jane@x.com" in source


@pytest.mark.parametrize("field", ["full_name", "location", "summary"])
def test_trailing_backslash_still_builds_the_pdf(tmp_path: Path, field: str) -> None:
    profile = MasterProfile(**{"full_name": "Jane", field: "Jane\\"})
    pdf, _ = compile_rendercv_pdf(build_rendercv_yaml(profile, {}), tmp_path, "r")
    assert pdf.exists()


def test_blank_end_date_reads_present() -> None:
    profile = MasterProfile(full_name="Jane", experience=[_job(start_date="May 2020")])
    entry = yaml.safe_load(build_rendercv_yaml(profile, {}))["cv"]["sections"]["Experience"][0]
    assert entry["date"] == "May 2020 – present"


@pytest.mark.parametrize("bad", ["50", "-5", "0.5", "10.1"])
def test_score_outside_1_to_10_is_not_saved(tmp_path: Path, bad: str) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.QUEUED)
    data = dict.fromkeys(("take_home_pay", "enjoyability", "travel_distance", "privacy_odds", "networking"), "5")
    reply = client.post(
        f"/jobs/{job_id}/scores", data={**data, "phase": "pre", "networking": bad}, follow_redirects=True
    )
    assert "Saved pre-interview score" not in reply.text
    good = client.post(f"/jobs/{job_id}/scores", data={**data, "phase": "pre"}, follow_redirects=True)
    assert "Saved pre-interview score (5.00/10)" in good.text
