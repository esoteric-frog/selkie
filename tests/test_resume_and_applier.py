"""Tests for the honest resume engine (RenderCV) and Playwright assisted form filler."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from selkie.config import Settings
from selkie.db import get_connection, get_job, init_db, update_master_profile, upsert_job
from selkie.llm import LLMClient
from selkie.models import (
    EducationItem,
    ExperienceItem,
    JobRecord,
    JobStatus,
    MasterProfile,
    ProjectItem,
)
from selkie.services.applier import run_assisted_fill
from selkie.services.resume import (
    SourceTraceEntry,
    approve_resume_draft,
    generate_resume_draft,
    get_latest_resume_draft,
    save_edited_resume_draft,
    validate_source_trace,
)


def _sample_profile() -> MasterProfile:
    """Create a realistic canonical MasterProfile for resume and autofill tests."""
    return MasterProfile(
        full_name="Clara Vance",
        email="clara.vance@example.com",
        phone="555-234-5678",
        location="Portland, OR",
        summary="Detail-oriented archival and systems specialist seeking quiet part-time work.",
        experience=[
            ExperienceItem(
                id="exp-1",
                company="Willamette Historical Archive",
                title="Cataloging Assistant",
                location="Portland, OR",
                start_date="2022-05",
                end_date="2024-08",
                highlights=[
                    "Digitized and indexed 3,400 archival records using SQLite metadata catalogs.",
                    "Audited accession spreadsheets for data integrity and consistent naming.",
                ],
            ),
            ExperienceItem(
                id="exp-2",
                company="Neighborhood Bookshop",
                title="Inventory Clerk",
                location="Portland, OR",
                start_date="2020-09",
                end_date="2022-04",
                highlights=[
                    "Maintained weekly stock counts and reconciled vendor packing slips.",
                ],
            ),
        ],
        skills=["SQLite", "Python", "Metadata Cataloging", "Document Scanning", "Excel"],
        projects=[
            ProjectItem(
                id="proj-1",
                name="LedgerScan",
                url="https://example.com/ledgerscan",
                summary="Python script that extracts structured CSV metadata from scanned index cards.",
                highlights=["Reduced manual transcription errors by checking field formats automatically."],
            )
        ],
        education=[
            EducationItem(
                id="edu-1",
                institution="Portland State University",
                area="Information Science",
                degree="BA",
                start_date="2016-09",
                end_date="2020-06",
                highlights=["Coursework in archival organization and database design."],
            )
        ],
        availability_notes="Available Tuesday through Friday, 16 hours per week.",
        honesty_rules="Never invent certifications, employers, or dates not listed here.",
    )


def test_validate_source_trace_rejects_fabricated_source_id() -> None:
    profile = _sample_profile()

    valid_trace = [
        SourceTraceEntry(
            section="summary",
            source_id="summary",
            original_text=profile.summary,
            tailored_text=profile.summary,
        ),
        SourceTraceEntry(
            section="experience",
            source_id="exp-1",
            original_text="Digitized and indexed 3,400 archival records.",
            tailored_text="Indexed 3,400 archival records in SQLite.",
        ),
    ]
    validate_source_trace(profile, valid_trace)

    fabricated_trace = [
        *valid_trace,
        SourceTraceEntry(
            section="experience",
            source_id="exp-99",
            original_text="Fabricated role",
            tailored_text="Fabricated senior director bullet",
        ),
    ]
    with pytest.raises(ValueError, match="exp-99"):
        validate_source_trace(profile, fabricated_trace)

    blank_id_trace = [
        SourceTraceEntry(
            section="projects",
            source_id="",
            original_text="Something",
            tailored_text="Something",
        )
    ]
    with pytest.raises(ValueError, match="Invalid source_id"):
        validate_source_trace(profile, blank_id_trace)


def test_generate_resume_draft_compiles_real_pdf_and_updates_db(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        profile = update_master_profile(conn, _sample_profile())
        job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:archive-1",
                source_board="indeed",
                title="Part-Time Records & Archive Assistant",
                company="Oregon Maritime Museum",
                location_raw="Portland, OR",
                description="Looking for a careful assistant to index archival records in SQLite and scan documents.",
                status=JobStatus.DRAFTING,
            ),
        )
        assert job.id is not None

        client = LLMClient(Settings(_env_file=None, llm_provider="anthropic"))
        assert client.is_configured is False

        output_dir = tmp_path / "resumes"
        draft = generate_resume_draft(conn, job.id, client, output_dir)

        assert draft.id is not None
        assert draft.job_id == job.id
        assert draft.pdf_path is not None
        pdf_file = Path(draft.pdf_path)
        assert pdf_file.exists()
        assert pdf_file.stat().st_size > 1000
        assert pdf_file.read_bytes().startswith(b"%PDF-")

        assert draft.preview_png_path is not None
        assert Path(draft.preview_png_path).exists()

        assert len(draft.source_trace) > 0
        validate_source_trace(profile, draft.source_trace)
        assert len(draft.answers) >= 2
        assert "Clara Vance" in draft.rendercv_yaml

        updated_job = get_job(conn, job.id)
        assert updated_job is not None
        assert updated_job.status == JobStatus.READY_TO_SUBMIT

        latest = get_latest_resume_draft(conn, job.id)
        assert latest is not None
        assert latest.id == draft.id
        assert latest.approved_at is None

        approved = approve_resume_draft(conn, draft.id)
        assert approved.approved_at is not None
    finally:
        conn.close()


def test_generate_resume_draft_rejects_llm_fabricated_source_id(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        update_master_profile(conn, _sample_profile())
        job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:archive-2",
                title="Archive Specialist",
                company="City Museum",
                description="Manage archival databases.",
                status=JobStatus.DRAFTING,
            ),
        )
        assert job.id is not None

        hallucinated_payload = {
            "summary": "Archival specialist.",
            "skills": ["SQLite", "Python"],
            "experience": [
                {
                    "source_id": "exp-999",
                    "highlights": ["Led archival team at imaginary museum."],
                }
            ],
            "projects": [],
            "education": [],
            "source_trace": [
                {
                    "section": "experience",
                    "source_id": "exp-999",
                    "original_text": "Imaginary role",
                    "tailored_text": "Led archival team at imaginary museum.",
                }
            ],
            "answers": [{"question": "Why?", "answer": "Great fit."}],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(hallucinated_payload)}}]},
            )

        settings = Settings(_env_file=None, llm_provider="openai", openai_api_key="test-key")
        client = LLMClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

        with pytest.raises(ValueError, match="exp-999"):
            generate_resume_draft(conn, job.id, client, tmp_path / "resumes")

        assert get_latest_resume_draft(conn, job.id) is None
    finally:
        conn.close()


class _FormCaptureServer:
    """Temporary local HTTP server serving application and CAPTCHA test HTML forms."""

    def __init__(self) -> None:
        self.captured_fields: dict[str, str] = {}
        self.submit_clicked = False
        self.routes: dict[str, str] = {}
        capture_server = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                html = capture_server.routes.get(self.path)
                if html is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                if self.path == "/capture":
                    payload = json.loads(raw_body)
                    capture_server.captured_fields[str(payload["field"])] = str(payload["value"])
                elif self.path == "/submitted":
                    capture_server.submit_clicked = True
                self.send_response(204)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


def test_run_assisted_fill_fills_form_uploads_pdf_and_never_submits(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        profile = update_master_profile(conn, _sample_profile())
        job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:apply-1",
                title="Archival Assistant",
                company="Pacific Historical Society",
                description="Organize historical records and maintain SQLite catalogs.",
                status=JobStatus.DRAFTING,
            ),
        )
        assert job.id is not None
        draft = generate_resume_draft(
            conn,
            job.id,
            LLMClient(Settings(_env_file=None, llm_provider="anthropic")),
            tmp_path / "resumes",
        )
        assert draft.pdf_path is not None
        pdf_path = Path(draft.pdf_path)
    finally:
        conn.close()

    server = _FormCaptureServer()
    server.routes["/apply"] = """<!doctype html>
<html>
  <body>
    <h1>Apply for Archival Assistant</h1>
    <form id="app-form" onsubmit="event.preventDefault(); fetch('/submitted', {method: 'POST'});">
      <label for="full_name">Full Name</label>
      <input id="full_name" name="full_name" type="text" oninput="report('full_name', this.value)" />

      <label for="email">Email Address</label>
      <input id="email" name="email" type="email" oninput="report('email', this.value)" />

      <label for="phone">Phone Number</label>
      <input id="phone" name="phone" type="tel" oninput="report('phone', this.value)" />

      <label for="location">City / Location</label>
      <input id="location" name="location" type="text" oninput="report('location', this.value)" />

      <label for="resume_file">Upload Resume (PDF)</label>
      <input id="resume_file" name="resume_file" type="file" onchange="report('resume_file', this.files[0]?.name || '')" />

      <label for="why_role">Why are you interested in this role?</label>
      <textarea id="why_role" name="why_role" oninput="report('why_role', this.value)"></textarea>

      <button type="submit" id="submit-btn" onclick="fetch('/submitted', {method: 'POST'})">Submit Application</button>
    </form>
    <script>
      function report(field, value) {
        navigator.sendBeacon('/capture', JSON.stringify({field, value}));
      }
    </script>
  </body>
</html>"""
    server.routes["/captcha"] = """<!doctype html>
<html>
  <body>
    <h1>Security Check</h1>
    <form>
      <input type="text" name="full_name" />
      <div class="g-recaptcha" data-sitekey="fake-site-key"></div>
      <button type="submit">Continue</button>
    </form>
  </body>
</html>"""
    server.routes["/login"] = """<!doctype html>
<html>
  <body>
    <h1>Please sign in to apply</h1>
    <form>
      <label for="email">Email</label>
      <input id="email" type="email" name="email" />
      <label for="password">Password</label>
      <input id="password" type="password" name="password" />
      <button type="submit">Sign In</button>
    </form>
  </body>
</html>"""

    server.start()
    try:
        answers_payload = [ans.model_dump() for ans in draft.answers]
        result = run_assisted_fill(
            url=server.url("/apply"),
            profile=profile,
            resume_pdf_path=pdf_path,
            answers=answers_payload,
            headless=True,
            keep_open_seconds=0.1,
        )

        assert result.status == "paused_for_review"
        assert result.uploaded_resume is True
        assert "full_name" in result.filled_fields
        assert "email" in result.filled_fields
        assert "phone" in result.filled_fields
        assert "resume_file" in result.filled_fields
        assert "why_role" in result.filled_fields

        assert server.captured_fields["full_name"] == "Clara Vance"
        assert server.captured_fields["email"] == "clara.vance@example.com"
        assert server.captured_fields["phone"] == "555-234-5678"
        assert server.captured_fields["location"] == "Portland, OR"
        assert server.captured_fields["resume_file"] == "Clara-Vance-Resume.pdf"
        assert "Archival Assistant" in server.captured_fields["why_role"]
        assert server.submit_clicked is False

        captcha_result = run_assisted_fill(
            url=server.url("/captcha"),
            profile=profile,
            resume_pdf_path=pdf_path,
            answers=answers_payload,
            headless=True,
        )
        assert captcha_result.status == "captcha_or_login_detected"
        assert captcha_result.filled_fields == []
        assert captcha_result.uploaded_resume is False

        login_result = run_assisted_fill(
            url=server.url("/login"),
            profile=profile,
            resume_pdf_path=pdf_path,
            answers=answers_payload,
            headless=True,
        )
        assert login_result.status == "captcha_or_login_detected"
        assert login_result.filled_fields == []
        assert login_result.uploaded_resume is False
    finally:
        server.stop()


def test_run_assisted_fill_keeps_window_open_for_requested_time(tmp_path: Path) -> None:
    server = _FormCaptureServer()
    server.routes["/apply"] = (
        '<!doctype html><form><label for="email">Email Address</label>'
        '<input id="email" name="email" type="email"></form>'
    )
    server.start()
    try:
        started = time.monotonic()
        result = run_assisted_fill(
            url=server.url("/apply"),
            profile=_sample_profile(),
            resume_pdf_path=None,
            headless=True,
            keep_open_seconds=1.5,
        )
        elapsed = time.monotonic() - started
    finally:
        server.stop()
    assert result.status == "paused_for_review"
    assert "email" in result.filled_fields
    assert elapsed >= 1.5


def test_edited_resume_compiles_new_draft_and_bad_yaml_keeps_old(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)
    conn = get_connection(db_path)
    update_master_profile(conn, _sample_profile())
    job = upsert_job(conn, JobRecord(external_id="t:edit", title="Archival Assistant", company="X"))
    assert job.id is not None
    out = tmp_path / "resumes"
    first = generate_resume_draft(
        conn, job.id, LLMClient(Settings(_env_file=None, llm_provider="anthropic")), out
    )

    edited_yaml = first.rendercv_yaml.replace("Clara Vance", "Clara B. Vance")
    second = save_edited_resume_draft(conn, job.id, edited_yaml, out)
    assert second.id is not None and first.id is not None
    assert second.id > first.id
    assert "Clara B. Vance" in second.rendercv_yaml
    assert second.source_trace == first.source_trace
    assert second.pdf_path is not None and Path(second.pdf_path).exists()
    pdf_bytes_before = Path(second.pdf_path).read_bytes()

    with pytest.raises(RuntimeError):
        save_edited_resume_draft(conn, job.id, "cv: [not: valid", out)
    latest = get_latest_resume_draft(conn, job.id)
    assert latest is not None and latest.id == second.id
    assert Path(second.pdf_path).exists()
    assert Path(second.pdf_path).read_bytes() == pdf_bytes_before
    assert not list(out.glob(f"job-{job.id}-edit*"))
    conn.close()


def test_generate_resume_draft_uses_fixed_master_resume_yaml_when_present(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)
    conn = get_connection(db_path)
    update_master_profile(conn, _sample_profile())
    job = upsert_job(conn, JobRecord(external_id="t:fixed", title="Clerk", company="Library"))
    assert job.id is not None

    out = tmp_path / "resumes"
    fixed_yaml = """cv:
  name: Fixed Master Name
  location: Exampleville, AZ
  sections:
    Summary:
      - Fixed approved resume text.
design:
  theme: harvard
"""
    (tmp_path / "master_resume.yaml").write_text(fixed_yaml, encoding="utf-8")

    draft = generate_resume_draft(
        conn, job.id, LLMClient(Settings(_env_file=None, llm_provider="anthropic")), out
    )
    assert draft.rendercv_yaml == fixed_yaml
    assert draft.pdf_path is not None and Path(draft.pdf_path).exists()
    assert draft.answers  # Q&A answers still generated for the job
    conn.close()
