"""Submit Gate routes: PDF preview, fact-check diff, assisted form fill, and mark applied."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from selkie.db import get_job, get_master_profile, get_user_preferences, list_jobs, update_job_status
from selkie.models import JobStatus
from selkie.routes.deps import get_db, get_settings_from_request, redirect_with_notice, render_page
from selkie.services.applier import AssistedApplyResult, resume_file_name, run_assisted_fill
from selkie.services.scoring import compute_job_rank
from selkie.services.resume import (
    TailoredAnswer,
    approve_resume_draft,
    current_resume_pdf,
    get_latest_resume_draft,
    save_edited_resume_draft,
    update_resume_draft_answers,
)

router = APIRouter()

_LAST_FILL_STATUS: dict[int, AssistedApplyResult] = {}
_FAILED_EDITS: dict[int, str] = {}


@router.get("/submit")
def submit_gate(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the Submit Gate page with ready_to_submit drafts and applied history."""
    prefs = get_user_preferences(conn)
    ready_jobs = list_jobs(conn, status=JobStatus.READY_TO_SUBMIT)
    ready_items: list[dict[str, Any]] = []
    for job in ready_jobs:
        assert job.id is not None
        draft = get_latest_resume_draft(conn, job.id)
        rank_result = compute_job_rank(job, prefs)
        settings = get_settings_from_request(request)
        fixed_yaml = (settings.data_dir / "master_resume.yaml").is_file()
        from_upload = draft is not None and not draft.rendercv_yaml
        pdf = current_resume_pdf(draft, settings.data_dir)
        uploaded = (settings.data_dir / "uploaded_resume.pdf").is_file()
        ready_items.append(
            {
                "fixed_resume": fixed_yaml or from_upload or uploaded,
                "can_remake": not (uploaded or (fixed_yaml and not from_upload)),
                "failed_edit": _FAILED_EDITS.pop(job.id, None),
                "download_name": resume_file_name(get_master_profile(conn).full_name),
                "job": job,
                "draft": draft,
                "pdf_filename": pdf.name if pdf else None,
                "is_hand_edited": draft is not None and draft.hand_edited,
                "fill_status": _LAST_FILL_STATUS.get(job.id),
                "rank": rank_result,
            }
        )
    ready_items.sort(
        key=lambda item: (item["rank"].final_score, -(item["job"].id or 0)),
        reverse=True,
    )

    applied_jobs = (
        list_jobs(conn, status=JobStatus.APPLIED)
        + list_jobs(conn, status=JobStatus.INTERVIEWING)
        + list_jobs(conn, status=JobStatus.OFFER)
    )
    applied_jobs.sort(key=lambda j: j.applied_at or j.updated_at or "", reverse=True)

    return render_page(
        request=request,
        conn=conn,
        template_name="submit_gate.html",
        active_nav="submit",
        context={
            "ready_items": ready_items,
            "applied_jobs": applied_jobs,
        },
    )


@router.post("/jobs/{job_id}/assisted-fill")
def trigger_assisted_fill(
    job_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Approve the latest resume draft and open Playwright assisted fill (stopping before submit)."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    draft = get_latest_resume_draft(conn, job_id)
    if draft is not None and draft.id is not None:
        draft = approve_resume_draft(conn, draft.id)

    if not job.url:
        return redirect_with_notice(
            "/submit",
            notice=f"Approved resume draft for {job.title}. No posting URL saved for browser fill.",
            notice_type="warn",
        )

    profile = get_master_profile(conn)
    pdf_path = current_resume_pdf(draft, get_settings_from_request(request).data_dir)
    answers = [ans.model_dump() for ans in draft.answers] if draft else []

    def _record_status(res: AssistedApplyResult) -> None:
        _LAST_FILL_STATUS[job_id] = res

    def _run_fill() -> None:
        try:
            res = run_assisted_fill(
                url=job.url,
                profile=profile,
                resume_pdf_path=pdf_path,
                answers=answers,
                headless=False,
                keep_open_seconds=None,
                on_filled=_record_status,
            )
            _LAST_FILL_STATUS[job_id] = res
        except Exception as exc:
            _LAST_FILL_STATUS[job_id] = AssistedApplyResult(
                status="error",
                url=job.url or "",
                message=str(exc),
            )

    threading.Thread(target=_run_fill, daemon=True).start()
    return redirect_with_notice(
        "/submit",
        notice=f"{job.title}: browser opening to fill fields. Check each field, then submit it yourself.",
        notice_type="pass",
    )


@router.post("/jobs/{job_id}/mark-applied")
def mark_job_applied(
    job_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Transition a job to applied status and stamp applied_at."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in (
        JobStatus.APPLIED,
        JobStatus.INTERVIEWING,
        JobStatus.OFFER,
        JobStatus.REJECTED,
        JobStatus.ARCHIVED,
    ):
        return redirect_with_notice(
            "/submit", notice=f"{job.title} already has a later stage. Nothing changed.", notice_type="warn"
        )
    update_job_status(conn, job_id, JobStatus.APPLIED)
    return redirect_with_notice(
        "/submit",
        notice=f"Marked {job.title} as applied.",
        notice_type="pass",
    )


@router.post("/jobs/{job_id}/resume/edit")
def edit_resume(
    job_id: int,
    request: Request,
    rendercv_yaml: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Compile the hand-edited resume and keep it as the newest draft."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if not rendercv_yaml.strip():
        return redirect_with_notice(
            "/submit", notice="Resume text is empty. Nothing changed.", notice_type="error"
        )
    resumes_dir = get_settings_from_request(request).data_dir / "resumes"
    try:
        save_edited_resume_draft(conn, job_id, rendercv_yaml, resumes_dir)
    except (ValueError, RuntimeError) as exc:
        _FAILED_EDITS[job_id] = rendercv_yaml
        return redirect_with_notice(
            "/submit",
            notice=f"Could not compile the edited resume: {exc}",
            notice_type="error",
        )
    _FAILED_EDITS.pop(job_id, None)
    return redirect_with_notice(
        "/submit", notice=f"Saved your resume edit for {job.title}.", notice_type="pass"
    )


@router.post("/jobs/{job_id}/answers/edit")
def edit_answers(
    job_id: int,
    questions: list[str] = Form(default=[]),
    answers: list[str] = Form(default=[]),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Update tailored Q&A answers on the latest draft for assisted fill and copying."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    paired = [
        TailoredAnswer(question=q.strip(), answer=a.strip())
        for q, a in zip(questions, answers, strict=False)
        if q.strip()
    ]
    try:
        update_resume_draft_answers(conn, job_id, paired)
    except ValueError as exc:
        return redirect_with_notice("/submit", notice=str(exc), notice_type="error")
    return redirect_with_notice(
        "/submit", notice=f"Saved tailored answers for {job.title}.", notice_type="pass"
    )
