"""Triage queue routes: job discovery, sample seeding, map data, reject, and approve."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re
import sqlite3
import threading
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from selkie.db import (
    delete_job,
    get_connection,
    get_job,
    get_job_by_external_id,
    get_user_preferences,
    list_avoid_zones,
    list_recent_rejections,
    list_jobs,
    record_rejection,
    update_job_monthly_net,
    update_job_review_inputs,
    update_job_status,
    upsert_job,
)
from selkie.models import JobRecord, JobStatus, RejectionInput, UserPreferences, is_web_url
from selkie.routes.onboarding import SKIP_COOKIE
from selkie.routes.deps import (
    MAX_NUMBER,
    get_db,
    get_llm_client,
    get_settings_from_request,
    redirect_with_notice,
    render_page,
)
from selkie.services.enricher import AI_FAILED_PREFIX, enrich_job
from selkie.services.filters import (
    blocked_word_reasons,
    compute_pay_projections,
    evaluate_job_against_preferences,
    location_reasons,
)
from selkie.services.geo import compute_drive_minutes, fetch_drive_isochrones, geocode_address
from selkie.services.resume import AIResumeError, generate_resume_draft
from selkie.services.scraper import (
    normalize_hourly_pay,
    parse_hours_from_description,
    scrape_and_ingest,
)

router = APIRouter()

SENT_STATUSES = (JobStatus.APPLIED, JobStatus.INTERVIEWING, JobStatus.OFFER)
_UNSENT_SAMPLE_SQL = (
    "external_id LIKE 'sample:%' AND status NOT IN "
    f"({', '.join(repr(s.value) for s in SENT_STATUSES)})"
)


class _ScanController:
    """Per-app background continuous scan state with cooperative stop."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.running = False
        self.stopping = False
        self.rounds = 0
        self.scraped = 0
        self.accepted = 0
        self.filtered_out = 0
        self.duplicates = 0
        self.enriched = 0
        self.last_error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "stopping": self.stopping,
                "stopped": self.stop_event.is_set(),
                "rounds": self.rounds,
                "scraped": self.scraped,
                "accepted": self.accepted,
                "filtered_out": self.filtered_out,
                "duplicates": self.duplicates,
                "enriched": self.enriched,
                "last_error": self.last_error,
            }


def _get_scan_controller(request: Request) -> _ScanController:
    ctrl = getattr(request.app.state, "scan_controller", None)
    if ctrl is None:
        ctrl = _ScanController()
        request.app.state.scan_controller = ctrl
    return ctrl

_DEFAULT_HOME_LAT = 30.2672
_DEFAULT_HOME_LNG = -97.7431

_AMOUNT = r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(k\b)?"
_PAY_UNIT = r"(?:\s*(?:(?:/|per\s|an?\s)\s*)?(hourly|hour|hr|annually|annual|yearly|year|yr|weekly|week|wk|monthly|month|mo)\b)?"
_HOURS_AHEAD = (
    r"[\d.]+\+?(?:\s*(?:-|–|—|to)\s*[\d.]+\+?)?[\s-]*"
    r"(?:hours|hrs|(?:hour|hr)[\s-]*(?:work[\s-]*)?(?:week|wk))\b"
)
_PAY_RE = re.compile(
    rf"\$\s*{_AMOUNT}\+?{_PAY_UNIT}(?:\s*(?:-|–|—|to)\s*(?:\$\s*|(?!{_HOURS_AHEAD})){_AMOUNT})?{_PAY_UNIT}",
    re.IGNORECASE,
)


_BENEFIT = r"(?:tuition|stipend|reimbursement|scholarship|allowance|bonus)"
_BENEFIT_AFTER_RE = re.compile(
    rf"\s*(?:(?:in|for|of|toward|towards)\s+)?(?:(?:housing|education|educational|college|annual|yearly|monthly|performance|signing|sign[\s-]on|retention|referral)\s+)*{_BENEFIT}\b",
    re.IGNORECASE,
)
_BENEFIT_BEFORE_RE = re.compile(
    rf"\b{_BENEFIT}(?:\s+(?:help|assistance|reimbursement|of|is|up|to))*[\s:]*$",
    re.IGNORECASE,
)


def _parse_hourly_pay_from_description(description: str | None) -> tuple[float | None, float | None]:
    """Extract an hourly pay range or single rate, converting other pay periods, from a job description."""
    hours_min, hours_max = parse_hours_from_description(description)
    weekly_hours = (hours_min + hours_max) / 2 if hours_min and hours_max else 40.0
    single: tuple[float | None, float | None] = (None, None)
    for match in _PAY_RE.finditer(description or ""):
        low, low_k, low_unit, high, high_k, high_unit = match.groups()
        unit = (high_unit or low_unit or "").lower()
        if not unit:
            continue
        if _BENEFIT_AFTER_RE.match(match.string, match.end()) or _BENEFIT_BEFORE_RE.search(
            match.string, 0, match.start()
        ):
            continue
        if high_k and not low_k and float(low.replace(",", "")) <= float(high.replace(",", "")):
            low_k = high_k
        amounts = [
            float(number.replace(",", "")) * (1000 if thousands else 1)
            for number, thousands in ((low, low_k), (high or low, high_k if high else low_k))
        ]
        interval = {"h": "hourly", "w": "weekly", "m": "monthly"}.get(unit[0], "yearly")
        lo, hi = normalize_hourly_pay(amounts[0], amounts[1], interval)
        if interval in ("weekly", "monthly") and lo is not None and hi is not None:
            lo, hi = (round(rate * 40.0 / weekly_hours, 2) for rate in (lo, hi))
        if lo is None or hi is None or not 5.0 <= lo <= hi <= 250.0:
            continue
        if high:
            return (lo, hi)
        if single == (None, None):
            single = (lo, hi)
    return single


def _build_sample_jobs(prefs: UserPreferences) -> list[JobRecord]:
    """Create 5 realistic part-time sample postings anchored near the user's home."""
    base_lat = prefs.home_lat if prefs.home_lat is not None else _DEFAULT_HOME_LAT
    base_lng = prefs.home_lng if prefs.home_lng is not None else _DEFAULT_HOME_LNG

    raw_specs: list[dict[str, Any]] = [
        {
            "external_id": "sample:archivist-1",
            "source_board": "indeed",
            "title": "Museum Archive Assistant",
            "company": "Riverside Heritage Collection",
            "company_domain": "riversideheritage.example",
            "url": "https://example.com/jobs/museum-archive-assistant",
            "location_raw": "Downtown, Austin, TX",
            "dlat": 0.045,
            "dlng": -0.025,
            "employment_type": "Part-time",
            "hourly_min": 24.0,
            "hourly_max": 27.0,
            "hours_min": 14.0,
            "hours_max": 18.0,
            "drive_minutes": 22.0,
            "description": (
                "Quiet back-office museum archive and cataloging role working 14 to 18 hours per week. "
                "Digitize records, label collection folders, and maintain database inventory independently."
            ),
        },
        {
            "external_id": "sample:maker-lab-2",
            "source_board": "google",
            "title": "University Maker Lab Technician",
            "company": "Lakeside Design Institute",
            "company_domain": "lakesidedesign.example",
            "url": "https://example.com/jobs/maker-lab-technician",
            "location_raw": "University Area, Austin, TX",
            "dlat": -0.028,
            "dlng": 0.095,
            "employment_type": "Part-time",
            "hourly_min": 26.0,
            "hourly_max": 30.0,
            "hours_min": 15.0,
            "hours_max": 20.0,
            "drive_minutes": 28.0,
            "description": (
                "Support faculty research projects and student studio equipment on a 15-20 hours/week schedule. "
                "Organize tool inventory, calibrate 3D printers, and collaborate with lab staff."
            ),
        },
        {
            "external_id": "sample:herbarium-3",
            "source_board": "zip_recruiter",
            "title": "Botanical Records Cataloger",
            "company": "Desert Flora Herbarium",
            "company_domain": "lakesideflora.example",
            "url": "https://example.com/jobs/botanical-records-cataloger",
            "location_raw": "East Side, Austin, TX",
            "dlat": 0.012,
            "dlng": 0.068,
            "employment_type": "Part-time",
            "hourly_min": 22.0,
            "hourly_max": 24.0,
            "hours_min": 12.0,
            "hours_max": 16.0,
            "drive_minutes": 19.0,
            "description": (
                "Independent library and specimen records digitization role, 12 to 16 hours per week. "
                "Low public foot traffic with flexible morning shifts and calm workspace."
            ),
        },
        {
            "external_id": "sample:bookstore-4",
            "source_board": "indeed",
            "title": "Rare Book Inventory Specialist",
            "company": "Copper Spine Books",
            "company_domain": "copperspine.example",
            "url": "https://example.com/jobs/rare-book-inventory",
            "location_raw": "North Park, Austin, TX",
            "dlat": 0.052,
            "dlng": 0.118,
            "employment_type": "Part-time",
            "hourly_min": None,
            "hourly_max": None,
            "hours_min": 12.0,
            "hours_max": 16.0,
            "drive_minutes": 25.0,
            "description": (
                "Back-room receiving, cataloging, and online order fulfillment for an independent bookshop. "
                "Pay discussed during interview. Schedule runs 12 to 16 hours per week."
            ),
        },
        {
            "external_id": "sample:studio-5",
            "source_board": "google",
            "title": "Studio Operations & Media Assistant",
            "company": "Camelback Sound Collective",
            "company_domain": "hillsidesound.example",
            "url": "https://example.com/jobs/studio-operations-assistant",
            "location_raw": "South Side, Austin, TX",
            "dlat": 0.062,
            "dlng": 0.032,
            "employment_type": "Part-time",
            "hourly_min": 21.0,
            "hourly_max": 25.0,
            "hours_min": 16.0,
            "hours_max": 20.0,
            "drive_minutes": 34.0,
            "description": (
                "Coordinate audio equipment checkouts, maintain session logs, and assist visiting producers "
                "16 to 20 hours per week in a creative studio environment."
            ),
        },
    ]

    jobs: list[JobRecord] = []
    for spec in raw_specs:
        missing_pay = spec["hourly_min"] is None and spec["hourly_max"] is None
        missing_hours = spec["hours_min"] is None and spec["hours_max"] is None
        projections = compute_pay_projections(
            hourly_min=spec["hourly_min"],
            hourly_max=spec["hourly_max"],
            hours_min=spec["hours_min"],
            hours_max=spec["hours_max"],
            effective_tax_rate=prefs.effective_tax_rate,
        )
        jobs.append(
            JobRecord(
                external_id=spec["external_id"],
                source_board=spec["source_board"],
                title=spec["title"],
                company=spec["company"],
                company_domain=spec["company_domain"],
                url=spec["url"],
                location_raw=spec["location_raw"],
                lat=round(base_lat + spec["dlat"], 6),
                lng=round(base_lng + spec["dlng"], 6),
                employment_type=spec["employment_type"],
                hourly_min=spec["hourly_min"],
                hourly_max=spec["hourly_max"],
                hours_per_week_min=spec["hours_min"],
                hours_per_week_max=spec["hours_max"],
                missing_pay=missing_pay,
                missing_hours=missing_hours,
                weekly_gross_min=projections["weekly_gross_min"],
                weekly_gross_max=projections["weekly_gross_max"],
                monthly_net_min=projections["monthly_net_min"],
                monthly_net_max=projections["monthly_net_max"],
                drive_minutes=spec["drive_minutes"],
                description=spec["description"],
                status=JobStatus.QUEUED,
            )
        )
    return jobs


def _kickoff_missing_overviews(
    request: Request,
    job_ids: list[int],
) -> None:
    """Enrich queued jobs missing an overview in the background even when not scanning."""
    if not job_ids:
        return
    lock = getattr(request.app.state, "enrich_lock", None)
    if lock is None:
        lock = threading.Lock()
        request.app.state.enrich_lock = lock
    in_flight: set[int] = getattr(request.app.state, "enriching_ids", None)
    if in_flight is None:
        in_flight = set()
        request.app.state.enriching_ids = in_flight
    pool = getattr(request.app.state, "enrich_pool", None)
    if pool is None:
        pool = ThreadPoolExecutor(max_workers=4)
        request.app.state.enrich_pool = pool

    settings = get_settings_from_request(request)
    llm_client = get_llm_client(request)

    to_submit: list[int] = []
    with lock:
        for jid in job_ids:
            if jid not in in_flight:
                in_flight.add(jid)
                to_submit.append(jid)

    for jid in to_submit:
        def _run(target_id: int = jid) -> None:
            econn: sqlite3.Connection | None = None
            try:
                if not settings.db_path.exists():
                    return
                econn = get_connection(settings.db_path)
                enrich_job(econn, target_id, llm_client)
            except Exception:
                pass
            finally:
                if econn is not None:
                    econn.close()
                with lock:
                    in_flight.discard(target_id)

        pool.submit(_run)


def refresh_overviews(
    request: Request,
    conn: sqlite3.Connection,
    job_ids: list[int],
) -> list[int]:
    """Redo these overviews: now when AI is off, else in the background. Return the pending ids.

    Page loads call this, so each job gets one AI try until the user asks again.
    """
    if not job_ids:
        return []
    llm_client = get_llm_client(request)
    if llm_client.is_configured:
        tried: set[int] = getattr(request.app.state, "auto_tried", set())
        request.app.state.auto_tried = tried
        fresh = [job_id for job_id in job_ids if job_id not in tried]
        tried.update(fresh)
        _kickoff_missing_overviews(request, fresh)
        in_flight = getattr(request.app.state, "enriching_ids", set())
        return [job_id for job_id in job_ids if job_id in fresh or job_id in in_flight]
    for job_id in job_ids:
        enrich_job(conn, job_id, llm_client)
    return []


def failed_overview_ids(jobs: list[JobRecord]) -> list[int]:
    return [
        job.id
        for job in jobs
        if job.id is not None and (job.ai_day_to_day or "").startswith(AI_FAILED_PREFIX)
    ]


def _current_view(request: Request) -> str:
    """Return the triage URL with its filters, without any old flash notice."""
    params = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key not in {"notice", "notice_type", "notice_key"}
    ]
    return f"/?{urlencode(params)}" if params else "/"


@router.get("/", response_model=None)
def triage_queue(
    request: Request,
    status: str = "queued",
    hide_unverified: str | None = None,
    sort: str = "fit",
    schedule: str = "all",
    q: str = "",
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the Triage Queue split view with job cards and interactive Leaflet map."""
    settings = get_settings_from_request(request)
    prefs = get_user_preferences(conn)
    if (
        not prefs.home_address
        and "notice" not in request.query_params
        and SKIP_COOKIE not in request.cookies
        and not request.headers.get("referer", "").partition("?")[0].endswith("/welcome")
        and conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() is None
    ):
        return RedirectResponse("/welcome", status_code=303)
    avoid_zones = list_avoid_zones(conn)

    bool_hide = (hide_unverified or "").strip().lower() in {"1", "true", "yes", "on"}
    status_arg = None if status == "all" else status
    jobs = list_jobs(
        conn,
        status=status_arg,
        hide_unverified=bool_hide,
        sort=sort,
        schedule=schedule,
        query=q,
    )
    if failed := failed_overview_ids(jobs):
        if not refresh_overviews(request, conn, failed):
            jobs = list_jobs(
                conn,
                status=status_arg,
                hide_unverified=bool_hide,
                sort=sort,
                schedule=schedule,
                query=q,
            )

    map_data = {
        "home_lat": prefs.home_lat,
        "home_lng": prefs.home_lng,
        "home_address": prefs.home_address,
        "min_drive_minutes": prefs.min_drive_minutes,
        "max_drive_minutes": prefs.max_drive_minutes,
        "ors_configured": bool((settings.ors_api_key or "").strip()),
        "avoid_zones": [zone.model_dump() for zone in avoid_zones],
        "jobs": [
            {
                "id": job.id,
                "title": job.title,
                "company": job.company,
                "lat": job.lat,
                "lng": job.lng,
                "drive_minutes": job.drive_minutes,
            }
            for job in jobs
        ],
    }

    has_sample_jobs = bool(
        conn.execute(f"SELECT 1 FROM jobs WHERE {_UNSENT_SAMPLE_SQL} LIMIT 1").fetchone()
    )
    has_real_jobs = bool(
        conn.execute(
            "SELECT 1 FROM jobs WHERE external_id IS NULL OR external_id NOT LIKE 'sample:%' LIMIT 1"
        ).fetchone()
    )

    ctrl = _get_scan_controller(request)
    scan_state = ctrl.snapshot()
    if scan_state["stopped"] and not scan_state["running"]:
        with ctrl.lock:
            ctrl.stop_event.clear()
            ctrl.rounds = 0

    return render_page(
        request=request,
        conn=conn,
        template_name="triage.html",
        active_nav="triage",
        context={
            "jobs": jobs,
            "prefs": prefs,
            "status_filter": status,
            "hide_unverified": bool_hide,
            "sort_by": sort,
            "schedule_filter": schedule,
            "search_query": q.strip(),
            "here": _current_view(request),
            "sent_statuses": SENT_STATUSES,
            "map_data": map_data,
            "has_sample_jobs": has_sample_jobs,
            "has_real_jobs": has_real_jobs,
            "scan_state": scan_state,
            "pending_overviews_count": 0,
        },
    )


@router.get("/review")
def review_queue(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the middle Review step with detailed AI overview, requirements, and people score."""
    prefs = get_user_preferences(conn)
    jobs = list_jobs(conn, status=JobStatus.DRAFTING, sort="fit")
    missing_ids = [
        job.id
        for job in jobs
        if job.id is not None
        and (
            not (job.ai_day_to_day or "").strip()
            or not (job.ai_requirements or "").strip()
            or job.ai_people_score is None
            or job.ai_day_to_day.startswith(AI_FAILED_PREFIX)
        )
    ]
    llm_client = get_llm_client(request)
    if missing_ids:
        missing_ids = refresh_overviews(request, conn, missing_ids)
        jobs = list_jobs(conn, status=JobStatus.DRAFTING, sort="fit")

    return render_page(
        request=request,
        conn=conn,
        template_name="review.html",
        active_nav="review",
        context={
            "jobs": jobs,
            "prefs": prefs,
            "pending_review_count": len(missing_ids),
            "ai_on": llm_client.is_configured,
        },
    )


@router.post("/jobs/{job_id}/shortlist")
def shortlist_job(
    job_id: int,
    request: Request,
    next_url: str = Form(default="/"),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Move a job from Triage into the Review stage and start its detailed AI overview."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    dest = _safe_next_url(next_url)
    if job.status in SENT_STATUSES:
        return _already_sent(job, dest)
    update_job_status(conn, job_id, JobStatus.DRAFTING)
    _kickoff_missing_overviews(request, [job_id])
    return redirect_with_notice(
        dest,
        notice=f"Moved {job.title} to Review.",
        notice_type="pass",
    )


@router.get("/api/isochrones")
def api_isochrones(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> JSONResponse:
    """Return ORS driving isochrone GeoJSON when configured, or empty JSON object."""
    settings = get_settings_from_request(request)
    prefs = get_user_preferences(conn)
    if prefs.home_lat is None or prefs.home_lng is None:
        return JSONResponse({})
    geojson = fetch_drive_isochrones(
        home_lat=prefs.home_lat,
        home_lng=prefs.home_lng,
        min_minutes=prefs.min_drive_minutes,
        max_minutes=prefs.max_drive_minutes,
        ors_api_key=settings.ors_api_key or "",
    )
    return JSONResponse(geojson or {})


@router.get("/jobs/scan/status")
def scan_jobs_status(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> JSONResponse:
    """Return live progress for the continuous background job scan and pending review overviews."""
    snap = _get_scan_controller(request).snapshot()
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM jobs
        WHERE status = 'drafting'
          AND (ai_day_to_day IS NULL OR TRIM(ai_day_to_day) = ''
               OR ai_requirements IS NULL OR TRIM(ai_requirements) = ''
               OR ai_people_score IS NULL)
        """
    ).fetchone()
    snap["pending_overviews"] = int(row["cnt"]) if row is not None else 0
    return JSONResponse(snap)


@router.post("/jobs/scan/stop")
def stop_scan_jobs(request: Request) -> RedirectResponse:
    """Signal the running background job scan to stop."""
    ctrl = _get_scan_controller(request)
    with ctrl.lock:
        if not ctrl.running:
            return redirect_with_notice("/", notice="No scan is currently running.", notice_type="warn")
        ctrl.stopping = True
        ctrl.stop_event.set()
        snap = {
            "accepted": ctrl.accepted,
            "scraped": ctrl.scraped,
        }
    return redirect_with_notice(
        "/",
        notice=f"Stopping scan ({snap['accepted']} accepted from {snap['scraped']} checked).",
        notice_type="warn",
    )


@router.post("/jobs/scan")
def scan_jobs(
    request: Request,
) -> RedirectResponse:
    """Start a continuous background job scan that runs until Stop is clicked."""
    ctrl = _get_scan_controller(request)
    with ctrl.lock:
        if ctrl.running:
            return redirect_with_notice(
                "/", notice="Scan is already running. Click Stop when finished.", notice_type="warn"
            )
        ctrl.stop_event.clear()
        ctrl.running = True
        ctrl.stopping = False
        ctrl.rounds = 0
        ctrl.scraped = 0
        ctrl.accepted = 0
        ctrl.filtered_out = 0
        ctrl.duplicates = 0
        ctrl.enriched = 0
        ctrl.last_error = None

    settings = get_settings_from_request(request)
    llm_client = get_llm_client(request)
    batch_size = 12

    def _run_loop() -> None:
        conn = get_connection(settings.db_path)
        round_idx = 0
        seen: set[str] = set()

        def _on_accepted(jid: int) -> None:
            with ctrl.lock:
                ctrl.accepted += 1
            job = get_job(conn, jid)
            if job is not None and blocked_word_reasons(job, get_user_preferences(conn)):
                update_job_status(conn, jid, JobStatus.REJECTED)
            enrich_job(conn, jid, llm_client)
            with ctrl.lock:
                ctrl.enriched += 1

        try:
            while not ctrl.stop_event.is_set():
                prefs = get_user_preferences(conn)
                avoid_zones = list_avoid_zones(conn)
                before_accepted = ctrl.accepted
                try:
                    counts = scrape_and_ingest(
                        conn,
                        prefs,
                        avoid_zones,
                        settings,
                        results_wanted=batch_size,
                        offset=round_idx * batch_size,
                        stop_event=ctrl.stop_event,
                        on_job_accepted=_on_accepted,
                    )
                except Exception as exc:
                    with ctrl.lock:
                        ctrl.last_error = str(exc)
                    break

                round_idx += 1
                with ctrl.lock:
                    ctrl.rounds = round_idx
                    ctrl.scraped += counts["scraped"]
                    if ctrl.accepted == before_accepted and counts["accepted"] > 0:
                        ctrl.accepted += counts["accepted"]
                    ctrl.filtered_out += counts["filtered_out"]
                    ctrl.duplicates += counts["duplicates"]

                found = getattr(counts, "external_ids", None)
                if counts["scraped"] == 0 or (found is not None and found <= seen):
                    break
                seen.update(found or ())
        finally:
            conn.close()
            with ctrl.lock:
                ctrl.running = False
                ctrl.stopping = False

    threading.Thread(target=_run_loop, daemon=True).start()
    return redirect_with_notice(
        "/",
        notice="Scanning Indeed and Glassdoor. Click Stop whenever you have enough jobs.",
        notice_type="pass",
    )


@router.post("/jobs/seed-sample")
def seed_sample_jobs(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Populate 5 realistic sample part-time jobs and enrich them for local testing."""
    prefs = get_user_preferences(conn)
    llm_client = get_llm_client(request)

    inserted = 0
    for sample in _build_sample_jobs(prefs):
        assert sample.external_id is not None
        if get_job_by_external_id(conn, sample.external_id) is not None:
            continue
        saved = upsert_job(conn, sample)
        if saved.id is not None:
            if blocked_word_reasons(saved, prefs):
                update_job_status(conn, saved.id, JobStatus.REJECTED)
            enrich_job(conn, saved.id, llm_client)
            inserted += 1

    if inserted == 0:
        return redirect_with_notice(
            "/",
            notice="Sample jobs are already loaded in your database.",
            notice_type="warn",
        )

    if llm_client.last_error:
        return redirect_with_notice(
            "/",
            notice=f"Loaded {inserted} sample jobs. AI failed: {llm_client.last_error}",
            notice_type="warn",
        )
    return redirect_with_notice(
        "/",
        notice=f"Loaded and enriched {inserted} sample part-time jobs.",
        notice_type="pass",
    )


@router.post("/jobs/clear-samples")
def clear_sample_jobs(
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Remove seeded sample jobs while keeping real scraped or manually added jobs."""
    with conn:
        cursor = conn.execute(f"DELETE FROM jobs WHERE {_UNSENT_SAMPLE_SQL}")
    deleted = cursor.rowcount or 0
    if deleted == 0:
        return redirect_with_notice("/", notice="No sample jobs to remove.", notice_type="warn")
    return redirect_with_notice("/", notice=f"Removed {deleted} sample job(s).", notice_type="pass")


@router.post("/jobs/add")
def add_job_by_link(
    request: Request,
    url: str = Form(...),
    title: str = Form(...),
    company: str = Form(default=""),
    location: str = Form(default=""),
    description: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Add a job the user found on their own to the triage queue."""
    clean_url = url.strip()
    clean_title = title.strip()
    if not clean_url or not clean_title:
        return redirect_with_notice(
            "/", notice="Job link and title are required.", notice_type="error"
        )

    if not is_web_url(clean_url):
        return redirect_with_notice(
            "/", notice="Job link must be a website that starts with http:// or https://.", notice_type="error"
        )

    external_id = f"manual:{clean_url}"
    existing_url = conn.execute(
        "SELECT id FROM jobs WHERE url_key(url) = url_key(?) LIMIT 1", (clean_url,)
    ).fetchone()
    if get_job_by_external_id(conn, external_id) is not None or existing_url is not None:
        return redirect_with_notice(
            "/", notice="That job link is already in Selkie.", notice_type="warn"
        )

    clean_location = location.strip() or None
    clean_description = description.strip() or None
    prefs = get_user_preferences(conn)
    settings = get_settings_from_request(request)

    hourly_min, hourly_max = _parse_hourly_pay_from_description(clean_description)
    hours_min, hours_max = parse_hours_from_description(clean_description)
    missing_pay = hourly_min is None and hourly_max is None
    missing_hours = hours_min is None and hours_max is None
    lat: float | None = None
    lng: float | None = None
    drive_minutes: float | None = None
    if clean_location:
        try:
            geocoded = geocode_address(conn, clean_location)
        except Exception:
            geocoded = None
        if geocoded is not None:
            lat, lng, _ = geocoded
            if prefs.home_lat is not None and prefs.home_lng is not None:
                try:
                    drive_minutes = compute_drive_minutes(
                        prefs.home_lat,
                        prefs.home_lng,
                        lat,
                        lng,
                        ors_api_key=settings.ors_api_key or "",
                    )
                except Exception:
                    drive_minutes = None

    candidate = JobRecord(
        external_id=external_id,
        source_board="manual",
        title=clean_title,
        company=company.strip() or None,
        url=clean_url,
        location_raw=clean_location,
        lat=lat,
        lng=lng,
        hourly_min=hourly_min,
        hourly_max=hourly_max,
        hours_per_week_min=hours_min,
        hours_per_week_max=hours_max,
        missing_pay=missing_pay,
        missing_hours=missing_hours,
        drive_minutes=drive_minutes,
        description=clean_description,
        status=JobStatus.QUEUED,
    )
    pay = evaluate_job_against_preferences(candidate, prefs, list_avoid_zones(conn))
    candidate.avoid_zone_hit = pay.avoid_zone_hit
    candidate.weekly_gross_min = pay.weekly_gross_min
    candidate.weekly_gross_max = pay.weekly_gross_max
    candidate.monthly_net_min = pay.monthly_net_min
    candidate.monthly_net_max = pay.monthly_net_max
    saved = upsert_job(conn, candidate)
    blocked = location_reasons(drive_minutes, pay.avoid_zone_hit, prefs) + blocked_word_reasons(saved, prefs)
    if blocked and saved.id is not None:
        update_job_status(conn, saved.id, JobStatus.REJECTED)
    llm_client = get_llm_client(request)
    if saved.id is not None:
        saved = enrich_job(conn, saved.id, llm_client) or saved
        if not blocked and saved.status == JobStatus.REJECTED:
            blocked = [r.note for r in list_recent_rejections(conn) if r.job_id == saved.id and r.note]
    if blocked:
        return redirect_with_notice(
            "/",
            notice=f"Added {saved.title} to Rejected. {'. '.join(blocked)}.",
            notice_type="warn",
        )
    if llm_client.last_error:
        return redirect_with_notice(
            "/",
            notice=f"Added {saved.title}. AI failed: {llm_client.last_error}",
            notice_type="warn",
        )
    return redirect_with_notice(
        "/", notice=f"Added {saved.title} to the queue.", notice_type="pass"
    )


@router.post("/jobs/{job_id}/delete")
def delete_job_route(
    job_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Delete a job record and its dependent rows."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    delete_job(conn, job_id)
    return redirect_with_notice("/", notice=f"Deleted {job.title}.", notice_type="warn")


def _already_sent(job: JobRecord, dest: str) -> RedirectResponse:
    """Refuse to undo a job the user already applied to."""
    return redirect_with_notice(
        dest,
        notice=f"{job.title} is already sent. Change its stage on the job page.",
        notice_type="warn",
    )


def _safe_next_url(next_url: str) -> str:
    cleaned = (next_url or "/").strip()
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        return cleaned
    return "/"


@router.post("/jobs/{job_id}/reject")
def reject_job(
    job_id: int,
    reason_tags: list[str] = Form(default=[]),
    note: str = Form(default=""),
    next_url: str = Form(default="/"),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Record No + Why feedback and remove the job from the active triage or review queue."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in SENT_STATUSES:
        return _already_sent(job, _safe_next_url(next_url))

    if job.status == JobStatus.REJECTED:
        return redirect_with_notice(
            _safe_next_url(next_url),
            notice=f"{job.title} is already rejected.",
            notice_type="warn",
        )

    cleaned_tags = [tag.strip() for tag in reason_tags if tag.strip()]
    record_rejection(
        conn,
        job_id,
        RejectionInput(reason_tags=cleaned_tags, note=note.strip()),
    )
    return redirect_with_notice(
        _safe_next_url(next_url),
        notice=f"Saved rejection feedback for {job.title}.",
        notice_type="warn",
    )


@router.post("/jobs/{job_id}/approve")
def approve_job(
    job_id: int,
    request: Request,
    next_url: str = Form(default="/"),
    enjoyability: str = Form(default=""),
    hourly_estimate: str = Form(default=""),
    drive_minutes_estimate: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Prepare the resume PDF for the job and move it to the Submit Gate."""
    job = get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    dest = _safe_next_url(next_url)
    if job.status in SENT_STATUSES:
        return _already_sent(job, dest)

    parsed_enjoy: float | None = None
    if enjoyability.strip():
        try:
            val = float(enjoyability.strip())
            if 1.0 <= val <= 10.0:
                parsed_enjoy = val
        except ValueError:
            parsed_enjoy = None

    if dest == "/review" and parsed_enjoy is None:
        return redirect_with_notice(
            dest,
            notice=f"Pick an enjoyability score (1 to 10) for {job.title} before approving.",
            notice_type="warn",
        )

    parsed_hourly: float | None = None
    if hourly_estimate.strip():
        try:
            h_val = float(hourly_estimate.strip())
            if 0 < h_val <= MAX_NUMBER:
                parsed_hourly = h_val
        except ValueError:
            parsed_hourly = None

    parsed_drive: float | None = None
    if drive_minutes_estimate.strip():
        try:
            d_val = float(drive_minutes_estimate.strip())
            if 0 <= d_val <= MAX_NUMBER:
                parsed_drive = d_val
        except ValueError:
            parsed_drive = None

    if parsed_enjoy is not None or parsed_hourly is not None or parsed_drive is not None:
        update_job_review_inputs(
            conn,
            job_id,
            enjoyability=parsed_enjoy,
            hourly_estimate=parsed_hourly,
            drive_minutes_estimate=parsed_drive,
        )

    if parsed_hourly is not None:
        estimated = get_job(conn, job_id)
        assert estimated is not None
        pay = evaluate_job_against_preferences(estimated, get_user_preferences(conn), [])
        update_job_monthly_net(conn, job_id, pay.monthly_net_min, pay.monthly_net_max)

    settings = get_settings_from_request(request)
    llm_client = get_llm_client(request)
    resumes_dir = settings.data_dir / "resumes"

    try:
        try:
            generate_resume_draft(conn, job_id, llm_client, resumes_dir)
        except AIResumeError:
            llm_client.last_error = "The AI sent a resume that Selkie could not trust."
            generate_resume_draft(conn, job_id, llm_client, resumes_dir, use_ai=False)
    except Exception as exc:
        return redirect_with_notice(
            dest,
            notice=f"Could not generate resume draft for {job.title}: {exc}",
            notice_type="error",
        )

    if llm_client.last_error:
        return redirect_with_notice(
            dest,
            notice=f"Approved {job.title} with a basic resume. AI failed: {llm_client.last_error}",
            notice_type="warn",
        )
    return redirect_with_notice(
        dest,
        notice=f"Approved {job.title} and queued it for Rank & Submit.",
        notice_type="pass",
    )
