"""First-run setup walkthrough and the built-in guide."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse

from selkie.db import get_user_preferences, update_user_preferences
from selkie.routes.deps import (
    OptionalFormNumber,
    OptionalFormWholeNumber,
    get_db,
    get_llm_client,
    get_settings_from_request,
    redirect_with_notice,
    render_page,
)
from selkie.routes.profile import save_uploaded_resume
from selkie.routes.settings import add_blocked_titles
from selkie.services.geo import MAX_ADDRESS_LENGTH, geocode_address

router = APIRouter()

SKIP_COOKIE = "selkie_skip_welcome"


@router.get("/welcome")
def view_welcome(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> Any:
    """Render the step-by-step first-run setup."""
    return render_page(
        request=request,
        conn=conn,
        template_name="welcome.html",
        active_nav="guide",
        context={"prefs": get_user_preferences(conn), "ai_on": get_llm_client(request).is_configured},
    )


@router.get("/welcome/skip")
def skip_welcome() -> RedirectResponse:
    """Remember that the user does not want the setup walkthrough."""
    response = RedirectResponse("/guide", status_code=303)
    response.set_cookie(SKIP_COOKIE, "1", max_age=31_536_000, samesite="lax")
    return response


@router.post("/welcome")
def save_welcome(
    request: Request,
    home_address: str = Form(...),
    max_drive_minutes: OptionalFormWholeNumber = None,
    min_hourly_pay: OptionalFormNumber = None,
    full_time_min_hourly_pay: OptionalFormNumber = None,
    search_terms: str = Form(default=""),
    blocked_titles: str = Form(default=""),
    resume: UploadFile | None = File(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Save the walkthrough answers, then show the guide."""
    address = home_address.strip()
    if not address:
        return redirect_with_notice(
            "/welcome", notice="Enter your city or address.", notice_type="error"
        )
    if len(address) > MAX_ADDRESS_LENGTH:
        return redirect_with_notice(
            "/welcome", notice="That address is too long.", notice_type="error"
        )
    prefs = get_user_preferences(conn)
    if address != prefs.home_address:
        prefs.home_lat = prefs.home_lng = None
    prefs.home_address = address
    geocoded = geocode_address(conn, address)
    if geocoded is not None:
        prefs.home_lat, prefs.home_lng, _ = geocoded
    if max_drive_minutes is not None:
        prefs.max_drive_minutes = max_drive_minutes
        prefs.min_drive_minutes = min(prefs.min_drive_minutes, max_drive_minutes)
    if min_hourly_pay is not None:
        prefs.min_hourly_pay = min_hourly_pay
    if full_time_min_hourly_pay is not None:
        prefs.full_time_min_hourly_pay = full_time_min_hourly_pay
    prefs.search_terms = [term.strip() for term in search_terms.split(",") if term.strip()]
    prefs.title_dealbreakers = []
    update_user_preferences(conn, prefs)
    add_blocked_titles(conn, blocked_titles)

    problems = []
    if prefs.home_lat is None:
        problems.append("Selkie cannot find that address on the map. Drive times are off.")
    if resume is not None and resume.filename:
        error = save_uploaded_resume(resume, get_settings_from_request(request).data_dir)
        if error:
            problems.append(error)
    notice = " ".join(["Setup saved.", *problems])
    notice_type = "warn" if problems else "pass"
    return redirect_with_notice("/guide", notice=notice, notice_type=notice_type)


@router.get("/guide")
def view_guide(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> Any:
    """Render the how-it-works walkthrough."""
    return render_page(
        request=request, conn=conn, template_name="guide.html", active_nav="guide", context={}
    )
