"""Behavior tests for the apply tester report: form fill, school text, drafts, unsaved warning."""

from __future__ import annotations

import base64
import email
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from playwright.sync_api import sync_playwright

from selkie.db import get_connection
from selkie.models import EducationItem
from selkie.services.gmail import create_gmail_draft_reply, list_gmail_threads, ingest_email_message
from selkie.services.resume import build_rendercv_yaml
from test_apply_report_findings import _box, _fill
from test_resume_and_applier import _sample_profile
from test_tester_findings import _add_job
from test_web_app import _make_client


def test_boxes_get_only_the_data_they_ask_for() -> None:
    captured = _fill(
        _box("First and last name", "both")
        + _box("Years of mobile development experience", "years")
        + _box("Email marketing experience (years)", "marketing")
        + _box("Degree name", "degree")
        + _box("Mobile number", "mobile")
        + _box("Email", "mail")
        + _box("Describe any gaps in your work experience", "gaps", "textarea")
    )
    profile = _sample_profile()
    assert captured.get("both") == profile.full_name
    assert not any(captured.get(key) for key in ("years", "marketing", "degree", "gaps"))
    assert captured.get("mobile") == profile.phone
    assert captured.get("mail") == profile.email


@pytest.mark.parametrize(("degree", "area"), [("", ""), ("BS", ""), ("", "Biology")])
def test_school_entry_holds_only_the_words_given(degree: str, area: str) -> None:
    profile = _sample_profile()
    profile.education = [EducationItem(id="e1", institution="State U", degree=degree, area=area)]
    entry = yaml.safe_load(build_rendercv_yaml(profile, {}))["cv"]["sections"]["Education"][0]
    words = [entry.get("area", ""), entry.get("degree", "")]
    assert sorted(w for w in words if w) == sorted(w for w in (degree, area) if w)


def test_reply_draft_points_at_the_message_id_header(tmp_path: Path) -> None:
    _, settings = _make_client(tmp_path)
    conn = get_connection(settings.db_path)
    ingest_email_message(
        conn,
        {"id": "m8", "threadId": "t8", "sender": "hr@acme.com", "subject": "Hello", "snippet": "Hi"},
    )
    service = MagicMock()
    service.users().messages().get().execute.return_value = {
        "payload": {"headers": [{"name": "Message-Id", "value": "<real-123@mail.example>"}]}
    }
    service.users().drafts().create().execute.return_value = {"id": "d1"}
    with patch("selkie.services.gmail._load_gmail_credentials", return_value=MagicMock()), patch(
        "selkie.services.gmail.build", return_value=service
    ):
        create_gmail_draft_reply(conn, list_gmail_threads(conn)[0].id, settings)
    conn.close()
    raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    sent = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    assert sent["In-Reply-To"] == sent["References"] == "<real-123@mail.example>"


def _unsaved(html: str, act: str) -> bool:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content(html)
        result = page.evaluate(act)
        browser.close()
    return bool(result)


def test_approve_saves_typed_estimates_without_a_warning(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    _add_job(settings.db_path, status="drafting")
    html = client.get("/review").text
    act = """() => {
        document.querySelector('.enjoy-btn[data-enjoy-value="7"]').click();
        document.querySelector('.review-hourly-est').value = '20';
        document.querySelector('.review-drive-est').value = '15';
        const form = document.querySelector('form.quick-approve-form');
        let warned = false, sent;
        window.confirm = () => { warned = true; return false; };
        form.addEventListener('submit', (ev) => { sent = new FormData(form); ev.preventDefault(); });
        form.requestSubmit();
        return warned || sent.get('hourly_estimate') !== '20' || sent.get('drive_minutes_estimate') !== '15';
    }"""
    assert not _unsaved(html, act)


def test_saved_scores_are_not_reported_as_unsaved(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    job_id = _add_job(settings.db_path)
    scores = dict.fromkeys(
        ("take_home_pay", "enjoyability", "travel_distance", "privacy_odds", "networking"), "10"
    )
    client.post(f"/jobs/{job_id}/scores", data={"phase": "pre", **scores})
    assert not _unsaved(client.get(f"/jobs/{job_id}").text, "() => hasUnsavedInput()")
