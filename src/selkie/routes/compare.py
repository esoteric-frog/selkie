"""Compare & grade routes: ranked comparison board, job detail, scoring, and interview prep."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from selkie.db import get_job, get_user_preferences, update_job_status
from selkie.models import JobScoreInput, JobStatus
from selkie.routes.deps import FormScore, get_db, get_llm_client, redirect_with_notice, render_page, stage_label
from selkie.routes.triage import failed_overview_ids, refresh_overviews
from selkie.services.gmail import close_suggestion, get_gmail_thread, suggested_status
from selkie.services.interview import (
    generate_interview_prep,
    get_interview_prep,
    save_interview_notes,
)
from selkie.services.scoring import get_comparison_board, get_job_scores, upsert_job_score

router = APIRouter()

MANUAL_STATUSES = (
    JobStatus.QUEUED,
    JobStatus.READY_TO_SUBMIT,
    JobStatus.APPLIED,
    JobStatus.INTERVIEWING,
    JobStatus.OFFER,
    JobStatus.REJECTED,
    JobStatus.ARCHIVED,
)


@router.get("/compare")
def compare_board(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the ranked Comparison Board across all active jobs."""
    board = get_comparison_board(conn)
    return render_page(
        request=request,
        conn=conn,
        template_name="compare.html",
        active_nav="compare",
        context={"board": board},
    )


@router.get("/jobs/{job_id}")
def job_detail(
    job_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render job details, pre/post scoring sliders, and the interview prep sheet."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if failed := failed_overview_ids([job]):
        refresh_overviews(request, conn, failed)
        job = get_job(conn, job_id)

    prefs = get_user_preferences(conn)
    scores = get_job_scores(conn, job_id)
    prep = get_interview_prep(conn, job_id)

    return render_page(
        request=request,
        conn=conn,
        template_name="job_detail.html",
        active_nav="",
        context={
            "job": job,
            "scores": scores,
            "prep": prep,
            "weights": prefs.score_weights.model_dump(),
            "manual_statuses": MANUAL_STATUSES,
        },
    )


@router.post("/jobs/{job_id}/status")
def set_job_status(
    job_id: int,
    status: str = Form(...),
    thread_id: int | None = Form(None),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Set a job's stage from the job page or from an inbox suggestion."""
    current = get_job(conn, job_id)
    if status not in {str(s) for s in MANUAL_STATUSES} and (current is None or status != current.status):
        raise HTTPException(status_code=400, detail="Unknown status")
    if thread_id is not None:
        thread = get_gmail_thread(conn, thread_id)
        if thread is None or thread.job_id != job_id or suggested_status(thread, current) != status:
            return redirect_with_notice("/inbox", notice="That suggestion no longer applies.", notice_type="warn")
    job = update_job_status(conn, job_id, status)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if thread_id is not None:
        close_suggestion(conn, thread_id)
    return redirect_with_notice(
        "/inbox" if thread_id is not None else f"/jobs/{job_id}", notice=f"Moved {job.title} to {stage_label(status)}.", notice_type="pass"
    )


@router.post("/jobs/{job_id}/scores")
def save_job_scores(
    job_id: int,
    *,
    phase: Literal["pre", "post"] = Form(...),
    take_home_pay: FormScore,
    enjoyability: FormScore,
    travel_distance: FormScore,
    privacy_odds: FormScore,
    networking: FormScore,
    notes: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Save pre-interview or post-interview rubric scores for a job."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    prefs = get_user_preferences(conn)
    saved = upsert_job_score(
        conn,
        job_id=job_id,
        score=JobScoreInput(
            phase=phase,
            take_home_pay=take_home_pay,
            enjoyability=enjoyability,
            travel_distance=travel_distance,
            privacy_odds=privacy_odds,
            networking=networking,
            notes=notes.strip(),
        ),
        weights=prefs.score_weights,
    )
    return redirect_with_notice(
        f"/jobs/{job_id}",
        notice=f"Saved {phase}-interview score ({saved['weighted_total']:.2f}/10).",
        notice_type="pass",
    )


@router.post("/jobs/{job_id}/interview-prep")
def create_or_regenerate_interview_prep(
    job_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Generate or regenerate the 8 standing + 4 role-specific interview questions."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    llm_client = get_llm_client(request)
    previous = get_interview_prep(conn, job_id)
    generate_interview_prep(conn, job_id, llm_client=llm_client)
    if llm_client.last_error:
        outcome = (
            "your old questions were kept"
            if previous and previous.role_questions
            else "built-in questions were used"
        )
        return redirect_with_notice(
            f"/jobs/{job_id}#interview-prep",
            notice=f"AI failed, so {outcome}. {llm_client.last_error}",
            notice_type="warn",
        )
    return redirect_with_notice(
        f"/jobs/{job_id}#interview-prep",
        notice="Generated interview prep sheet with 8 standing and 4 role-specific questions.",
        notice_type="pass",
    )


@router.post("/jobs/{job_id}/interview-notes")
def update_interview_notes(
    job_id: int,
    user_notes: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Persist interview notes for a job."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    save_interview_notes(conn, job_id, user_notes)
    return redirect_with_notice(
        f"/jobs/{job_id}#interview-prep",
        notice="Saved interview notes.",
        notice_type="pass",
    )
