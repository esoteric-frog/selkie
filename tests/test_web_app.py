"""End-to-end integration tests for the Selkie FastAPI web app and templates."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from selkie.config import Settings
from selkie.db import (
    update_master_profile,
    get_connection,
    get_job,
    get_master_profile,
    get_user_preferences,
    list_avoid_zones,
    list_jobs,
    list_recent_rejections,
    update_user_preferences,
    upsert_job,
)
from selkie.main import create_app
from selkie.models import JobRecord, JobStatus
from selkie.services.applier import AssistedApplyResult
from selkie.services.gmail import ingest_email_message
from selkie.services.interview import CORE_INTERVIEW_QUESTIONS
from selkie.services.resume import get_latest_resume_draft
from test_resume_and_applier import _sample_profile


def _fill_profile(db: Path) -> None:
    conn = get_connection(db)
    try:
        update_master_profile(conn, _sample_profile())
    finally:
        conn.close()


def _make_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    settings = Settings(
        _env_file=None,
        llm_provider="anthropic",
        db_path=tmp_path / "selkie.db",
        data_dir=tmp_path / "data",
        gmail_credentials_path=tmp_path / "data" / "gmail_credentials.json",
        gmail_token_path=tmp_path / "data" / "gmail_token.json",
    )
    app = create_app(settings)
    client = TestClient(app)
    client.cookies.set("selkie_skip_welcome", "1")
    return client, settings


def test_all_primary_pages_and_health_return_200(tmp_path: Path) -> None:
    """All six primary routes, static CSS, and health check return HTTP 200 without em dashes."""
    client, _ = _make_client(tmp_path)

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert "backdrop-filter" in css_resp.text
    assert "\u2014" not in css_resp.text
    assert "text-transform: uppercase" not in css_resp.text

    for path in ("/", "/submit", "/compare", "/inbox", "/profile", "/settings"):
        resp = client.get(path)
        assert resp.status_code == 200, f"GET {path} failed with {resp.status_code}"
        assert "\u2014" not in resp.text, f"Found em dash on {path}"
        assert "Triage queue" in resp.text
        assert "Submit gate" in resp.text


def test_full_job_lifecycle_triage_submit_compare_and_interview_prep(tmp_path: Path) -> None:
    """Seed sample jobs, reject one, approve & compile PDF, mark applied, score, and prep."""
    client, settings = _make_client(tmp_path)

    # Populate MasterProfile so tailored PDF uses real entries.
    prof_resp = client.post(
        "/profile",
        data={
            "full_name": "Jordan Mercer",
            "email": "jordan@example.com",
            "phone": "602-555-0142",
            "location": "Phoenix, AZ",
            "summary": "Detail-oriented cataloger and lab technician.",
            "skills": "Cataloging, Archival Research, Python, Inventory",
            "availability_notes": "Available Tuesday through Friday mornings.",
            "honesty_rules": "Only state verified experience.",
        },
    )
    assert prof_resp.status_code == 200
    assert "Jordan Mercer" in prof_resp.text

    exp_resp = client.post(
        "/profile/experience",
        data={
            "company": "Valley Civic Library",
            "title": "Archive Clerk",
            "location": "Phoenix, AZ",
            "start_date": "2023-01",
            "end_date": "present",
            "highlights": "Cataloged 1,400 archival records\nMaintained digital collection inventory",
        },
    )
    assert exp_resp.status_code == 200
    assert "exp-1" in exp_resp.text

    # Seed 5 sample jobs.
    seed_resp = client.post("/jobs/seed-sample")
    assert seed_resp.status_code == 200
    assert "Museum Archive Assistant" in seed_resp.text
    assert "Rare Book Inventory Specialist" in seed_resp.text
    assert "Missing pay" in seed_resp.text

    conn = get_connection(settings.db_path)
    try:
        queued_jobs = list_jobs(conn, status=JobStatus.QUEUED)
        assert len(queued_jobs) == 5
        reject_target = next(j for j in queued_jobs if j.title == "Rare Book Inventory Specialist")
        approve_target = next(j for j in queued_jobs if j.title == "Museum Archive Assistant")
        other_job = next(j for j in queued_jobs if j.title == "University Maker Lab Technician")
    finally:
        conn.close()

    # Reject one job with No + Why tags and a note.
    rej_resp = client.post(
        f"/jobs/{reject_target.id}/reject",
        data={
            "reason_tags": ["Low pay", "Too customer-facing"],
            "note": "Pay is unlisted and too close to retail.",
        },
    )
    assert rej_resp.status_code == 200
    assert f'id="job-card-{reject_target.id}"' not in rej_resp.text
    assert "Rare Book Inventory Specialist" not in client.get("/").text

    conn = get_connection(settings.db_path)
    try:
        rejections = list_recent_rejections(conn)
        assert len(rejections) == 1
        assert rejections[0].job_id == reject_target.id
        assert set(rejections[0].reason_tags) == {"Low pay", "Too customer-facing"}
        assert "retail" in rejections[0].note
    finally:
        conn.close()

    # Approve another job -> generates real RenderCV PDF and stays on Triage queue.
    app_resp = client.post(f"/jobs/{approve_target.id}/approve")
    assert app_resp.status_code == 200
    assert "Approved" in app_resp.text
    submit_page = client.get("/submit")
    assert "Museum Archive Assistant" in submit_page.text
    assert "Fact-check diff" in submit_page.text

    conn = get_connection(settings.db_path)
    try:
        draft = get_latest_resume_draft(conn, approve_target.id)
        assert draft is not None
        assert draft.pdf_path is not None
        pdf_path = Path(draft.pdf_path)
        assert pdf_path.exists()
        assert pdf_path.stat().st_size > 1000
    finally:
        conn.close()

    # Verify PDF endpoint serves compiled PDF and blocks path traversal.
    pdf_resp = client.get(f"/files/resumes/{pdf_path.name}")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert client.get("/files/resumes/..%2Fselkie.db").status_code == 404

    # Mark applied moves job from ready_to_submit to applied.
    applied_resp = client.post(f"/jobs/{approve_target.id}/mark-applied")
    assert applied_resp.status_code == 200
    assert "No resumes waiting at the submit gate" in applied_resp.text
    assert "Museum Archive Assistant" in applied_resp.text

    conn = get_connection(settings.db_path)
    try:
        assert len(list_jobs(conn, status=JobStatus.READY_TO_SUBMIT)) == 0
        applied = list_jobs(conn, status=JobStatus.APPLIED)
        assert len(applied) == 1
        assert applied[0].id == approve_target.id
    finally:
        conn.close()

    # Submit high post-interview scores on other_job and lower scores on approve_target.
    score_high = client.post(
        f"/jobs/{other_job.id}/scores",
        data={
            "phase": "post",
            "take_home_pay": "9.5",
            "enjoyability": "9.0",
            "travel_distance": "9.0",
            "privacy_odds": "9.5",
            "networking": "9.0",
            "notes": "Great lab setup and clear hours.",
        },
    )
    assert score_high.status_code == 200

    score_low = client.post(
        f"/jobs/{approve_target.id}/scores",
        data={
            "phase": "post",
            "take_home_pay": "5.0",
            "enjoyability": "5.0",
            "travel_distance": "5.0",
            "privacy_odds": "5.0",
            "networking": "5.0",
            "notes": "Less growth than expected.",
        },
    )
    assert score_low.status_code == 200

    compare_resp = client.get("/compare")
    assert compare_resp.status_code == 200
    pos_high = compare_resp.text.index("University Maker Lab Technician")
    pos_low = compare_resp.text.index("Museum Archive Assistant")
    assert pos_high < pos_low

    # Generate interview prep and verify all 8 core questions + notes persistence.
    prep_resp = client.post(f"/jobs/{other_job.id}/interview-prep")
    assert prep_resp.status_code == 200
    for core_q in CORE_INTERVIEW_QUESTIONS:
        assert core_q in prep_resp.text

    notes_resp = client.post(
        f"/jobs/{other_job.id}/interview-notes",
        data={"user_notes": "Talked with lab lead, flexible Tuesday/Thursday schedule."},
    )
    assert notes_resp.status_code == 200
    assert "flexible Tuesday/Thursday schedule" in notes_resp.text


def test_preferences_and_avoid_zones_round_trip(tmp_path: Path) -> None:
    """Preferences, weights, and avoid zone add/delete persist via HTTP forms."""
    client, settings = _make_client(tmp_path)

    pref_resp = client.post(
        "/settings/preferences",
        data={
            "home_address": "100 N Central Ave, Phoenix, AZ",
            "home_lat": "33.4495",
            "home_lng": "-112.0739",
            "min_drive_minutes": "15",
            "max_drive_minutes": "45",
            "min_hourly_pay": "20.0",
            "min_hours_per_week": "12.0",
            "max_hours_per_week": "20.0",
            "min_monthly_take_home": "1250.0",
            "effective_tax_rate": "0.18",
            "search_terms": "archivist, lab assistant",
            "dealbreakers": "cold calling, commission",
            "weight_take_home_pay": "0.3",
            "weight_enjoyability": "0.25",
            "weight_travel_distance": "0.15",
            "weight_privacy_odds": "0.2",
            "weight_networking": "0.1",
            "action": "save",
        },
    )
    assert pref_resp.status_code == 200
    assert "100 N Central Ave, Phoenix, AZ" in pref_resp.text

    conn = get_connection(settings.db_path)
    try:
        prefs = get_user_preferences(conn)
        assert prefs.home_lat == 33.4495
        assert prefs.max_drive_minutes == 45
        assert prefs.min_monthly_take_home == 1250.0
        assert prefs.search_terms == ["archivist", "lab assistant"]
        assert prefs.dealbreakers == ["cold calling", "commission"]
        assert prefs.score_weights.privacy_odds == 0.2
    finally:
        conn.close()

    add_zone_resp = client.post(
        "/settings/avoid-zones",
        data={
            "name": "Neighborhood Gym",
            "address": "200 E Camelback Rd",
            "lat": "33.5092",
            "lng": "-112.0710",
            "radius_miles": "2.5",
            "radius_minutes": "6",
        },
    )
    assert add_zone_resp.status_code == 200
    assert "Neighborhood Gym" in add_zone_resp.text

    conn = get_connection(settings.db_path)
    try:
        zones = list_avoid_zones(conn)
        assert len(zones) == 1
        zone_id = zones[0].id
        assert zone_id is not None
    finally:
        conn.close()

    del_resp = client.post(f"/settings/avoid-zones/{zone_id}/delete")
    assert del_resp.status_code == 200
    assert "Neighborhood Gym" not in del_resp.text

    conn = get_connection(settings.db_path)
    try:
        assert list_avoid_zones(conn) == []
    finally:
        conn.close()


def test_inbox_funnel_checklist_and_offline_draft_reply(tmp_path: Path) -> None:
    """Inbox shows OAuth checklist when unconfigured and handles thread draft/read actions."""
    client, settings = _make_client(tmp_path)

    # Seed sample jobs so the ingested email matches a tracked job.
    client.post("/jobs/seed-sample")

    conn = get_connection(settings.db_path)
    try:
        thread = ingest_email_message(
            conn,
            {
                "id": "msg-web-1",
                "threadId": "thr-web-1",
                "sender": "recruiting@heardheritage.org",
                "subject": "Interview invite for Museum Archive Assistant",
                "snippet": "Would you like to schedule a call next Tuesday?",
                "unread": True,
            },
        )
        assert thread.id is not None
        assert thread.classification == "interview_invite"
    finally:
        conn.close()

    inbox_resp = client.get("/inbox")
    assert inbox_resp.status_code == 200
    assert "5-step Gmail OAuth setup" in inbox_resp.text
    assert "Interview invite" in inbox_resp.text
    assert "Museum Archive Assistant" in inbox_resp.text

    sync_resp = client.post("/inbox/sync")
    assert sync_resp.status_code == 200
    assert "Gmail not connected yet" in sync_resp.text

    draft_resp = client.post(f"/inbox/{thread.id}/draft-reply")
    assert draft_resp.status_code == 200
    assert "Reply draft preview" in draft_resp.text
    assert "Re: Interview invite for Museum Archive Assistant" in draft_resp.text

    read_resp = client.post(f"/inbox/{thread.id}/read")
    assert read_resp.status_code == 200
    assert "Marked thread as read" in read_resp.text


def test_assisted_fill_route_returns_at_once_and_keeps_browser_open(
    tmp_path: Path, monkeypatch
) -> None:
    client, _ = _make_client(tmp_path)
    client.post("/jobs/seed-sample")
    conn = get_connection(tmp_path / "selkie.db")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]
    conn.close()

    calls: list[dict] = []
    entered = threading.Event()
    release = threading.Event()

    def slow_fill(**kwargs):
        calls.append(kwargs)
        entered.set()
        release.wait(5)
        return AssistedApplyResult(status="paused_for_review", url=kwargs["url"], message="ok")

    monkeypatch.setattr("selkie.routes.submit.run_assisted_fill", slow_fill)
    started = time.monotonic()
    resp = client.post(f"/jobs/{job.id}/assisted-fill")
    took = time.monotonic() - started
    entered.wait(2)
    release.set()

    assert resp.status_code == 200
    assert took < 2
    assert "browser" in resp.text.lower()
    assert calls and calls[0]["keep_open_seconds"] is None


def test_job_status_can_be_set_by_hand(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    client.post("/jobs/seed-sample")
    conn = get_connection(tmp_path / "selkie.db")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]

    resp = client.post(f"/jobs/{job.id}/status", data={"status": "offer"})
    assert resp.status_code == 200
    assert list_jobs(conn, status=JobStatus.OFFER)[0].id == job.id

    applied = client.post(f"/jobs/{job.id}/status", data={"status": "applied"})
    assert applied.status_code == 200
    row = conn.execute("SELECT status, applied_at FROM jobs WHERE id = ?", (job.id,)).fetchone()
    assert row["status"] == "applied" and row["applied_at"]

    bad = client.post(f"/jobs/{job.id}/status", data={"status": "hacked"}, follow_redirects=False)
    assert bad.status_code == 400
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (job.id,)).fetchone()["status"] == "applied"

    missing = client.post("/jobs/99999/status", data={"status": "offer"}, follow_redirects=False)
    assert missing.status_code == 404
    conn.close()


def test_resume_edit_route_shows_error_and_keeps_draft_on_bad_yaml(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    _fill_profile(tmp_path / "selkie.db")
    client.post("/jobs/seed-sample")
    conn = get_connection(tmp_path / "selkie.db")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]
    client.post(f"/jobs/{job.id}/approve")
    before = get_latest_resume_draft(conn, job.id)
    assert before is not None

    resp = client.post(f"/jobs/{job.id}/resume/edit", data={"rendercv_yaml": "cv: [broken"})
    assert resp.status_code == 200
    assert "could not compile" in resp.text.lower()
    after = get_latest_resume_draft(conn, job.id)
    assert after is not None and after.id == before.id
    conn.close()


def test_add_job_by_link_once(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    form = {
        "url": "https://jobs.example.org/clerk-42",
        "title": "Library Clerk",
        "company": "City Library",
        "location": "Tempe, AZ",
        "description": "Shelve books. 15 hours per week. $18 per hour.",
    }
    first = client.post("/jobs/add", data=form)
    assert first.status_code == 200
    assert "Library Clerk" in first.text

    second = client.post("/jobs/add", data=form)
    assert "already" in second.text.lower()

    conn = get_connection(tmp_path / "selkie.db")
    rows = conn.execute(
        "SELECT status, url, source_board FROM jobs WHERE title = 'Library Clerk'"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["status"] == "queued"
    assert rows[0]["url"] == form["url"]
    assert rows[0]["source_board"] == "manual"

    missing = client.post("/jobs/add", data={"url": "https://x.org/1"})
    assert missing.status_code == 422


def test_profile_items_edit_in_place_and_keep_id(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    client.post(
        "/profile/experience",
        data={"company": "Acme", "title": "Clerk", "highlights": "Filed"},
    )
    conn = get_connection(tmp_path / "selkie.db")
    exp_id = get_master_profile(conn).experience[0].id

    resp = client.post(
        "/profile/experience",
        data={
            "item_id": exp_id,
            "company": "Acme Corp",
            "title": "Senior clerk",
            "highlights": "Filed\nSorted",
        },
    )
    assert resp.status_code == 200
    profile = get_master_profile(conn)
    assert len(profile.experience) == 1
    item = profile.experience[0]
    assert (item.id, item.company, item.title, item.highlights) == (
        exp_id,
        "Acme Corp",
        "Senior clerk",
        ["Filed", "Sorted"],
    )

    bad = client.post(
        "/profile/experience",
        data={"item_id": "exp-99", "company": "Z", "title": "Z"},
    )
    assert "not found" in bad.text.lower()
    assert len(get_master_profile(conn).experience) == 1

    client.post("/profile/projects", data={"name": "Shelf app"})
    proj_id = get_master_profile(conn).projects[0].id
    client.post("/profile/projects", data={"item_id": proj_id, "name": "Shelf app 2"})
    assert [p.name for p in get_master_profile(conn).projects] == ["Shelf app 2"]
    assert get_master_profile(conn).projects[0].id == proj_id

    client.post("/profile/education", data={"institution": "ASU"})
    edu_id = get_master_profile(conn).education[0].id
    client.post("/profile/education", data={"item_id": edu_id, "institution": "Arizona State"})
    assert [e.institution for e in get_master_profile(conn).education] == ["Arizona State"]
    assert get_master_profile(conn).education[0].id == edu_id
    conn.close()


def test_add_job_by_link_parses_pay_hours_dedupes_url_and_rejects_blank(
    tmp_path: Path, monkeypatch
) -> None:
    client, _ = _make_client(tmp_path)
    conn = get_connection(tmp_path / "selkie.db")
    prefs = get_user_preferences(conn)
    prefs.home_lat = 33.4484
    prefs.home_lng = -112.0740
    update_user_preferences(conn, prefs)
    upsert_job(
        conn,
        JobRecord(
            external_id="indeed:existing-99",
            source_board="indeed",
            title="Existing Scraped Role",
            url="https://jobs.example.org/scraped-99",
            status=JobStatus.QUEUED,
        ),
    )

    monkeypatch.setattr(
        "selkie.routes.triage.geocode_address",
        lambda _conn, _addr: (33.4255, -111.9400, "Tempe, AZ"),
    )

    blank = client.post("/jobs/add", data={"url": "   ", "title": "   "})
    assert blank.status_code == 200
    assert "required" in blank.text.lower()

    dup_scraped = client.post(
        "/jobs/add",
        data={"url": "https://jobs.example.org/scraped-99", "title": "Duplicate"},
    )
    assert dup_scraped.status_code == 200
    assert "already" in dup_scraped.text.lower()
    assert len(conn.execute("SELECT id FROM jobs WHERE url = ?", ("https://jobs.example.org/scraped-99",)).fetchall()) == 1

    added = client.post(
        "/jobs/add",
        data={
            "url": "https://jobs.example.org/parsed-1",
            "title": "Archivist Aide",
            "company": "Tempe Museum",
            "location": "Tempe, AZ",
            "description": "Catalog records. 15-18 hours per week at $22-$25/hr.",
        },
    )
    assert added.status_code == 200
    saved = [j for j in list_jobs(conn, status=JobStatus.QUEUED) if j.title == "Archivist Aide"][0]
    assert saved.hourly_min == 22.0
    assert saved.hourly_max == 25.0
    assert saved.hours_per_week_min == 15.0
    assert saved.hours_per_week_max == 18.0
    assert saved.missing_pay is False
    assert saved.missing_hours is False
    assert saved.monthly_net_min is not None and saved.monthly_net_min > 0
    assert saved.drive_minutes is not None and saved.drive_minutes > 0
    conn.close()


def test_delete_job_and_clear_sample_jobs(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    assert "Sample jobs" in client.get("/").text

    client.post("/jobs/seed-sample")
    page_with_samples = client.get("/").text
    assert "Clear samples" in page_with_samples

    client.post(
        "/jobs/add",
        data={"url": "https://jobs.example.org/keep-me", "title": "Keep Me Role"},
    )
    assert "Sample jobs" not in client.get("/").text

    cleared = client.post("/jobs/clear-samples")
    assert cleared.status_code == 200
    assert "Keep Me Role" in cleared.text
    assert "Museum Archive Assistant" not in cleared.text

    conn = get_connection(tmp_path / "selkie.db")
    remaining = list_jobs(conn, status=None)
    assert [j.title for j in remaining] == ["Keep Me Role"]
    keep_id = remaining[0].id
    assert keep_id is not None

    deleted = client.post(f"/jobs/{keep_id}/delete")
    assert deleted.status_code == 200
    assert get_job(conn, keep_id) is None

    missing = client.post("/jobs/99999/delete", follow_redirects=False)
    assert missing.status_code == 404
    conn.close()


def test_submit_gate_pdf_cache_buster_hand_edited_pill_and_qa_edit(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    _fill_profile(tmp_path / "selkie.db")
    client.post("/jobs/seed-sample")
    conn = get_connection(tmp_path / "selkie.db")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]
    assert job.id is not None
    client.post(f"/jobs/{job.id}/approve")
    first = get_latest_resume_draft(conn, job.id)
    assert first is not None

    page1 = client.get("/submit").text
    assert f"?v={first.id}" in page1
    assert "Hand-edited" not in page1

    edited_yaml = first.rendercv_yaml + "\n# hand edited\n"
    edit_resp = client.post(f"/jobs/{job.id}/resume/edit", data={"rendercv_yaml": edited_yaml})
    assert edit_resp.status_code == 200
    second = get_latest_resume_draft(conn, job.id)
    assert second is not None and second.id != first.id
    assert f"?v={second.id}" in edit_resp.text
    assert "Hand-edited" in edit_resp.text

    qa_resp = client.post(
        f"/jobs/{job.id}/answers/edit",
        data={
            "questions": ["Why this role?", "Availability?"],
            "answers": ["Great fit for archives.", "Mon-Wed mornings."],
        },
    )
    assert qa_resp.status_code == 200
    assert "Great fit for archives." in qa_resp.text
    updated = get_latest_resume_draft(conn, job.id)
    assert updated is not None
    assert [(a.question, a.answer) for a in updated.answers] == [
        ("Why this role?", "Great fit for archives."),
        ("Availability?", "Mon-Wed mornings."),
    ]
    conn.close()


def test_assisted_fill_records_error_or_gate_status_on_submit_page(
    tmp_path: Path, monkeypatch
) -> None:
    client, _ = _make_client(tmp_path)
    _fill_profile(tmp_path / "selkie.db")
    client.post("/jobs/seed-sample")
    conn = get_connection(tmp_path / "selkie.db")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]
    assert job.id is not None
    client.post(f"/jobs/{job.id}/approve")
    conn.close()

    done = threading.Event()

    def failing_fill(**kwargs):
        res = AssistedApplyResult(
            status="captcha_or_login_detected",
            url=kwargs["url"],
            message="Login wall detected; sign in manually.",
        )
        cb = kwargs.get("on_filled")
        if cb is not None:
            cb(res)
        done.set()
        return res

    monkeypatch.setattr("selkie.routes.submit.run_assisted_fill", failing_fill)
    resp = client.post(f"/jobs/{job.id}/assisted-fill")
    assert resp.status_code == 200
    assert done.wait(2)

    page = client.get("/submit").text
    assert "Login wall detected; sign in manually." in page


def test_base_template_has_no_unused_htmx_and_env_path_anchors_to_root(tmp_path: Path) -> None:
    from selkie.routes.settings import _resolve_env_path

    client, _ = _make_client(tmp_path)
    assert "htmx.org" not in client.get("/").text

    rel_settings = Settings(_env_file=None, data_dir=Path("data"))
    assert _resolve_env_path(rel_settings).name == ".env"
    assert _resolve_env_path(rel_settings).is_absolute()
    assert (_resolve_env_path(rel_settings).parent / "pyproject.toml").exists()


def test_triage_sort_and_filter_controls_and_scan_loader(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    conn = get_connection(tmp_path / "selkie.db")
    upsert_job(
        conn,
        JobRecord(
            external_id="t:1",
            title="Slow High Pay Role",
            company="Alpha Corp",
            employment_type="Full-time",
            hourly_min=32.0,
            hourly_max=32.0,
            hours_per_week_min=40.0,
            monthly_net_max=4700.0,
            drive_minutes=45.0,
            ai_fit_score=7.0,
            status=JobStatus.QUEUED,
        ),
    )
    upsert_job(
        conn,
        JobRecord(
            external_id="t:2",
            title="Close Part Time Role",
            company="Beta Library",
            employment_type="Part-time",
            hourly_min=18.0,
            hourly_max=18.0,
            hours_per_week_min=16.0,
            monthly_net_max=1060.0,
            drive_minutes=12.0,
            ai_fit_score=9.2,
            status=JobStatus.QUEUED,
        ),
    )
    conn.close()

    by_pay = client.get("/?sort=hourly_desc").text
    assert by_pay.index("Slow High Pay Role") < by_pay.index("Close Part Time Role")

    by_drive = client.get("/?sort=drive_asc").text
    assert by_drive.index("Close Part Time Role") < by_drive.index("Slow High Pay Role")

    only_ft = client.get("/?schedule=full_time").text
    assert "Slow High Pay Role" in only_ft
    assert "Close Part Time Role" not in only_ft

    only_pt = client.get("/?schedule=part_time").text
    assert "Close Part Time Role" in only_pt
    assert "Slow High Pay Role" not in only_pt

    by_query = client.get("/?q=Beta").text
    assert "Close Part Time Role" in by_query
    assert "Slow High Pay Role" not in by_query

    assert "scan-loading-card" in by_pay
    assert "scan-jobs-form" in by_pay


def test_settings_full_time_pay_floor_and_fixed_resume_hides_tailoring_clutter(
    tmp_path: Path,
) -> None:
    client, settings = _make_client(tmp_path)
    save_resp = client.post(
        "/settings/preferences",
        data={
            "min_hourly_pay": "15",
            "full_time_min_hourly_pay": "22.5",
            "min_hours_per_week": "10",
            "max_hours_per_week": "20",
        },
    )
    assert save_resp.status_code == 200
    assert "Full-time min hourly" in save_resp.text
    conn = get_connection(settings.db_path)
    assert get_user_preferences(conn).full_time_min_hourly_pay == 22.5

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "master_resume.yaml").write_text(
        "cv:\n  name: Test User\n  sections:\n    Summary:\n      - Ready.\ndesign:\n  theme: harvard\n",
        encoding="utf-8",
    )
    client.post("/jobs/seed-sample")
    job = list_jobs(conn, status=JobStatus.QUEUED)[0]
    conn.close()
    assert job.id is not None

    app_resp = client.post(f"/jobs/{job.id}/approve")
    assert app_resp.status_code == 200
    assert "Triage queue" in app_resp.text
    submit_resp = client.get("/submit")
    assert submit_resp.status_code == 200
    assert "Resume PDF preview" in submit_resp.text
    assert "Make again" not in submit_resp.text
    assert "Edit resume" not in submit_resp.text
    assert "Fact-check diff" not in submit_resp.text


def test_continuous_scan_runs_until_stop_button_clicked(
    tmp_path: Path, monkeypatch
) -> None:
    client, _ = _make_client(tmp_path)
    offsets_seen: list[int] = []
    round_two_reached = threading.Event()

    def fake_scrape(conn, prefs, avoid_zones, settings, results_wanted=12, sites=None, offset=0, stop_event=None, on_job_accepted=None):
        offsets_seen.append(offset)
        if len(offsets_seen) >= 2:
            round_two_reached.set()
            if stop_event is not None:
                stop_event.wait(3)
        return {"scraped": 5, "accepted": 2, "filtered_out": 3, "duplicates": 0}

    monkeypatch.setattr("selkie.routes.triage.scrape_and_ingest", fake_scrape)

    started = time.monotonic()
    resp = client.post("/jobs/scan")
    assert resp.status_code == 200
    assert time.monotonic() - started < 2.0
    assert "/jobs/scan/stop" in resp.text
    assert "Stop" in resp.text

    assert round_two_reached.wait(3.0)
    status = client.get("/jobs/scan/status").json()
    assert status["running"] is True
    assert status["accepted"] >= 2

    stop_resp = client.post("/jobs/scan/stop")
    assert stop_resp.status_code == 200

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not client.get("/jobs/scan/status").json()["running"]:
            break
        time.sleep(0.05)

    final_status = client.get("/jobs/scan/status").json()
    assert final_status["running"] is False
    assert offsets_seen[:2] == [0, 12]
    assert "/jobs/scan/stop" not in client.get("/").text


def test_job_card_shows_overview_under_title(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    client.post(
        "/jobs/add",
        data={
            "url": "https://jobs.example.org/overview-1",
            "title": "Parts Runner",
            "company": "Desert Supply",
            "description": "Pick warehouse orders, check packing lists, and deliver parts to local shops.",
        },
    )
    html = client.get("/").text
    assert 'class="job-overview"' in html
    assert "Pick warehouse orders" in html
    assert html.index("Parts Runner") < html.index("Pick warehouse orders") < html.index("pay-ledger")
    assert "Privacy:" not in html
    assert "Networking:" not in html
    assert "quick-no-form" in html
    assert "quick-approve-form" in html
    assert 'key !== "a" && key !== "l"' in html

    conn = get_connection(tmp_path / "selkie.db")
    job_id = list_jobs(conn, status=JobStatus.QUEUED)[0].id
    assert job_id is not None
    no_resp = client.post(f"/jobs/{job_id}/reject")
    assert no_resp.status_code == 200
    assert list_jobs(conn, status=JobStatus.QUEUED) == []
    conn.close()


def test_review_stage_generates_detailed_overview_requirements_and_people_score(
    tmp_path: Path,
) -> None:
    client, settings = _make_client(tmp_path)
    _fill_profile(settings.db_path)
    conn = get_connection(settings.db_path)
    job = upsert_job(
        conn,
        JobRecord(
            external_id="review:1",
            title="Shop Helper",
            company="Creek Garage",
            description=(
                "Responsibilities: Keep tools organized, sweep bays, and assist mechanics with parts. "
                "Requirements: Valid driver's license and ability to lift 40 pounds."
            ),
            status=JobStatus.QUEUED,
        ),
    )
    conn.close()
    assert job.id is not None

    shortlist_resp = client.post(f"/jobs/{job.id}/shortlist")
    assert shortlist_resp.status_code == 200

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        st = client.get("/jobs/scan/status").json()
        if st["pending_overviews"] == 0:
            break
        time.sleep(0.05)

    review_html = client.get("/review").text
    assert "Shop Helper" in review_html
    assert "Required (experience &amp; certs)" in review_html
    assert "Valid driver" in review_html
    assert "People contact (1 to 10)" in review_html
    assert "/ 10" in review_html

    blocked_resp = client.post(f"/jobs/{job.id}/approve", data={"next_url": "/review"})
    assert blocked_resp.status_code == 200
    assert "enjoyability score" in blocked_resp.text.lower()
    assert "Shop Helper" in blocked_resp.text

    approve_resp = client.post(
        f"/jobs/{job.id}/approve",
        data={
            "next_url": "/review",
            "enjoyability": "8",
            "hourly_estimate": "22",
            "drive_minutes_estimate": "12",
        },
    )
    assert approve_resp.status_code == 200
    assert "No jobs waiting for review" in approve_resp.text
    assert "Shop Helper" in client.get("/submit").text

    rank_resp = client.get("/rank")
    assert rank_resp.status_code == 200
    assert "Shop Helper" in rank_resp.text
    assert "Value vs. Enjoyability" in rank_resp.text
    assert "8 / 10" in rank_resp.text

    update_resp = client.post(
        f"/rank/{job.id}/enjoyability",
        data={"enjoyability": "9"},
    )
    assert update_resp.status_code == 200
    assert "Updated enjoyability for Shop Helper to 9/10." in update_resp.text


def test_settings_persists_rank_equation_weights(tmp_path: Path) -> None:
    client, _settings = _make_client(tmp_path)

    resp = client.post(
        "/settings/preferences",
        data={
            "rank_pay_weight": "0.50",
            "rank_enjoy_weight": "0.30",
            "rank_commute_weight": "0.20",
        },
    )
    assert resp.status_code == 200
    rank_html = client.get("/rank").text
    assert "50%" in rank_html
    assert "30%" in rank_html
    assert "20%" in rank_html
