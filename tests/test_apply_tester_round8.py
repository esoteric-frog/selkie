from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from selkie.db import get_connection, get_job
from selkie.models import ExperienceItem, JobStatus, MasterProfile
from selkie.services.applier import run_assisted_fill
from selkie.services.gmail import ingest_email_message
from selkie.services.resume import build_rendercv_yaml
from tests.test_apply_findings_round5 import _add_job, _make_client

_PROFILE = MasterProfile(full_name="Jane Doe", email="jane@x.com", phone="(555) 123-4567")


def _fill(tmp_path: Path, body: str):
    page = tmp_path / "form.html"
    page.write_text(f"<!doctype html><form>{body}</form>", encoding="utf-8")
    return run_assisted_fill(
        page.as_uri(),
        _PROFILE,
        None,
        answers=[{"question": "Why do you want this job?", "answer": "WHY-ANSWER"}],
        headless=True,
    )


def test_title_alone_does_not_match_another_company(tmp_path: Path) -> None:
    _, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path, status=JobStatus.APPLIED)
    conn = get_connection(settings.db_path)
    title = get_job(conn, job_id).title
    record = ingest_email_message(
        conn,
        {
            "id": "m1",
            "sender": "Globex <no-reply@greenhouse.io>",
            "subject": f"Your application for {title} at Globex",
            "snippet": "Unfortunately we are not moving forward.",
        },
    )
    assert record.job_id is None
    assert get_job(conn, job_id).status == JobStatus.APPLIED


def test_gmail_html_codes_are_decoded(tmp_path: Path) -> None:
    _, settings = _make_client(tmp_path)
    record = ingest_email_message(
        get_connection(settings.db_path),
        {"id": "m1", "snippet": "We won&#39;t be inviting you to interview."},
    )
    assert record.snippet == "We won't be inviting you to interview."
    assert record.classification == "rejection"


def test_number_box_does_not_stop_the_fill(tmp_path: Path) -> None:
    result = _fill(
        tmp_path,
        '<input name="full_name"><input type="number" name="phone"><input type="email" name="email">'
        '<label>Cover letter<textarea name="cover"></textarea></label>',
    )
    assert result.status == "paused_for_review", result.message
    assert len(result.filled_fields) == 3


@pytest.mark.parametrize(
    "widget",
    [
        '<div class="g-recaptcha" data-size="invisible" style="display:none"></div>',
        '<div class="g-recaptcha" data-size="invisible" data-sitekey="k"></div>',
    ],
)
def test_invisible_captcha_does_not_stop_the_fill(tmp_path: Path, widget: str) -> None:
    result = _fill(tmp_path, f'<input type="email" name="email">{widget}')
    assert result.status == "paused_for_review", result.message
    assert result.filled_fields


def test_college_major_question_stays_empty(tmp_path: Path) -> None:
    result = _fill(tmp_path, '<label>Why did you choose your college major?<textarea name="q"></textarea></label>')
    assert result.status == "paused_for_review"
    assert result.filled_fields == []


@pytest.mark.parametrize(
    ("start", "end", "shown"),
    [("2023", "", "2023 – present"), ("2020", "2022", "2020 – 2022"), ("2020-05", "2022", "May 2020 – 2022")],
)
def test_year_only_dates_add_no_months(start: str, end: str, shown: str) -> None:
    job = ExperienceItem(id="e", company="Acme", title="Clerk", start_date=start, end_date=end)
    profile = MasterProfile(full_name="Jane", experience=[job])
    entry = yaml.safe_load(build_rendercv_yaml(profile, {}))["cv"]["sections"]["Experience"][0]
    assert entry["date"] == shown
    assert "start_date" not in entry and "end_date" not in entry


def test_rank_message_shows_the_saved_score(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    response = client.post(f"/rank/{job_id}/enjoyability", data={"enjoyability": "50"}, follow_redirects=False)
    location = response.headers["location"]
    notice = parse_qs(urlsplit(location).query)["notice"][0]
    assert notice.endswith(" to 10/10.")
