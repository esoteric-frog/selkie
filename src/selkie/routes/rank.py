"""Rank & Quadrant Graph routes for comparing approved jobs."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from selkie.db import (
    get_job,
    get_user_preferences,
    list_jobs,
    update_job_review_inputs,
)
from selkie.models import JobStatus
from selkie.routes.deps import FormNumber, get_db, redirect_with_notice, render_page
from selkie.services.scoring import compute_job_rank

router = APIRouter()


@router.get("/rank")
def rank_board(
    request: Request,
    include_applied: bool = Query(default=False),
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the interactive Quadrant Graph and ranked leaderboard for approved jobs."""
    prefs = get_user_preferences(conn)
    jobs = list_jobs(conn, status=JobStatus.READY_TO_SUBMIT)
    if include_applied:
        jobs = (
            jobs
            + list_jobs(conn, status=JobStatus.APPLIED)
            + list_jobs(conn, status=JobStatus.INTERVIEWING)
            + list_jobs(conn, status=JobStatus.OFFER)
        )

    ranked_items: list[dict[str, Any]] = []
    for job in jobs:
        if job.id is None:
            continue
        rank = compute_job_rank(job, prefs)
        ranked_items.append({"job": job, "rank": rank})

    ranked_items.sort(
        key=lambda item: (
            item["rank"].final_score,
            item["rank"].value_score,
            item["rank"].enjoy_score,
            -(item["job"].id or 0),
        ),
        reverse=True,
    )

    graph_points: list[dict[str, Any]] = []
    for idx, item in enumerate(ranked_items, start=1):
        job = item["job"]
        rank = item["rank"]
        item["position"] = idx
        graph_points.append(
            {
                "id": job.id,
                "position": idx,
                "title": job.title,
                "company": job.company or "Unknown company",
                "status": str(job.status),
                "is_applied": job.status != JobStatus.READY_TO_SUBMIT,
                "final_score": rank.final_score,
                "value_score": rank.value_score,
                "pay_score": rank.pay_score,
                "commute_score": rank.commute_score,
                "enjoy_score": rank.enjoy_score,
                "hourly_rate": rank.hourly_rate,
                "effective_hourly": rank.effective_hourly,
                "drive_minutes": rank.drive_minutes,
                "is_full_time": rank.is_full_time,
                "is_estimated": rank.is_estimated,
                "pay_estimated": rank.pay_estimated,
                "drive_estimated": rank.drive_estimated,
                "quadrant": rank.quadrant,
            }
        )

    w_total = max(
        0.0001,
        prefs.rank_pay_weight + prefs.rank_enjoy_weight + prefs.rank_commute_weight,
    )
    weight_pcts = {
        "pay": round(prefs.rank_pay_weight / w_total * 100),
        "enjoy": round(prefs.rank_enjoy_weight / w_total * 100),
        "commute": round(prefs.rank_commute_weight / w_total * 100),
    }

    return render_page(
        request=request,
        conn=conn,
        template_name="rank.html",
        active_nav="rank",
        context={
            "ranked_items": ranked_items,
            "graph_points": graph_points,
            "include_applied": include_applied,
            "weight_pcts": weight_pcts,
        },
    )


@router.post("/rank/{job_id}/enjoyability")
def update_rank_enjoyability(
    job_id: int,
    enjoyability: FormNumber,
    include_applied: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Update a job's enjoyability rating inline from the Rank page."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    update_job_review_inputs(conn, job_id, enjoyability=enjoyability)
    extra = {"include_applied": "1"} if include_applied == "1" else None
    saved = get_job(conn, job_id).user_enjoyability
    return redirect_with_notice(
        "/rank",
        notice=f"Updated enjoyability for {job.title} to {saved:.0f}/10.",
        notice_type="pass",
        extra_params=extra,
    )
