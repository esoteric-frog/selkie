"""Job enrichment via pluggable LLM or deterministic heuristic fallback."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from selkie.db import (
    get_job,
    get_master_profile,
    get_user_preferences,
    list_recent_rejections,
    record_rejection,
    seed_pre_job_score,
    update_job_enrichment,
)
from selkie.llm.client import LLMClient, LLMError, plain_text
from selkie.models import (
    EnrichmentResult,
    JobRecord,
    JobScoreInput,
    MasterProfile,
    RejectionInput,
    RejectionRecord,
    ScoreWeights,
    UserPreferences,
)

AI_FAILED_PREFIX = "AI failed, so built-in rules wrote this."

_QUIET_SIGNALS = (
    "archive",
    "catalog",
    "data entry",
    "back office",
    "independent",
    "quiet",
    "library",
    "inventory",
    "records",
    "research",
)
_NOISY_SIGNALS = (
    "call center",
    "cold call",
    "fast-paced",
    "high volume",
    "sales quota",
    "upsell",
    "telemarketing",
    "retail",
)
_NETWORKING_SIGNALS = (
    "university",
    "museum",
    "nonprofit",
    "studio",
    "lab",
    "coordinator",
    "research",
    "library",
    "member",
    "community",
)


def _clamp_score(value: float) -> float:
    """Clamp a rubric score to the 1.0 to 10.0 range rounded to 2 decimals."""
    return round(max(1.0, min(10.0, value)), 2)


def _weighted_average(
    take_home_pay: float,
    enjoyability: float,
    travel_distance: float,
    privacy_odds: float,
    networking: float,
    weights: ScoreWeights,
) -> float:
    """Compute a weighted average fit score using user preference weights."""
    total_w = (
        weights.take_home_pay
        + weights.enjoyability
        + weights.travel_distance
        + weights.privacy_odds
        + weights.networking
    )
    if total_w <= 0:
        return round(
            (take_home_pay + enjoyability + travel_distance + privacy_odds + networking) / 5.0,
            2,
        )
    weighted = (
        take_home_pay * weights.take_home_pay
        + enjoyability * weights.enjoyability
        + travel_distance * weights.travel_distance
        + privacy_odds * weights.privacy_odds
        + networking * weights.networking
    ) / total_w
    return _clamp_score(weighted)


def build_enrichment_prompt(
    job: JobRecord,
    prefs: UserPreferences,
    recent_rejections: list[RejectionRecord],
    profile: MasterProfile | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) incorporating rejection memory and candidate background."""
    system_prompt = (
        "You are a candid personal job search analyst evaluating roles for fit and eligibility. "
        "Assess the posting realistically across five 1-to-10 dimensions: "
        "take_home_pay, enjoyability, travel_distance, privacy_odds (10 = very low odds of running into someone you already know at work, 1 = high public foot traffic near familiar areas), "
        "and networking (useful professional or community connections). "
        "Pay close attention to the user's recent 'No + Why' rejections so you flag similar patterns early. "
        "For ai_day_to_day, write a plain-English 2 to 3 sentence overview of what this job is and the concrete tasks the person will actually do on a normal shift. Ignore company mission statements, pay disclaimers, benefits lists, and EOE boilerplate. Avoid buzzwords and never use em dashes. "
        "For ai_requirements, list the specific experience, certifications, licenses, or degrees required (or 'None listed (entry-level)' if none). "
        "For ai_people_score, return an integer 1 to 10 for how many people the worker deals with on a normal shift (1 = solo/back-office, 5 = small crew or occasional guests, 10 = constant public crowds/customers). "
        "Check whether the candidate is realistically eligible based on their profile below: set qualified to false ONLY if the job clearly requires a license, certification, college degree, or specialized multi-year field experience the candidate does not have. "
        "Respond with a single JSON object containing exact keys: "
        "ai_day_to_day (string), ai_requirements (string), ai_people_score (integer 1-10), "
        "ai_privacy_note (string), ai_networking_note (string), "
        "ai_fit_score (number 1-10), take_home_pay (number 1-10), enjoyability (number 1-10), "
        "travel_distance (number 1-10), privacy_odds (number 1-10), networking (number 1-10), "
        "qualified (boolean), disqualifier_reason (string, empty if qualified), "
        "notes (string). Do not include markdown fences or extra keys."
    )

    pay_str = "Unlisted"
    if job.hourly_min is not None or job.hourly_max is not None:
        lo = job.hourly_min if job.hourly_min is not None else job.hourly_max
        hi = job.hourly_max if job.hourly_max is not None else job.hourly_min
        pay_str = f"${lo:.2f}-${hi:.2f}/hr" if lo != hi else f"${lo:.2f}/hr"

    hours_str = "Unlisted"
    if job.hours_per_week_min is not None or job.hours_per_week_max is not None:
        hlo = job.hours_per_week_min if job.hours_per_week_min is not None else job.hours_per_week_max
        hhi = job.hours_per_week_max if job.hours_per_week_max is not None else job.hours_per_week_min
        hours_str = f"{hlo:.0f}-{hhi:.0f} hrs/wk" if hlo != hhi else f"{hlo:.0f} hrs/wk"

    monthly_str = "Unlisted"
    if job.monthly_net_min is not None and job.monthly_net_max is not None:
        monthly_str = f"${job.monthly_net_min:.2f}-${job.monthly_net_max:.2f}/mo net"

    drive_str = f"{job.drive_minutes:.1f} min" if job.drive_minutes is not None else "Unknown"

    if recent_rejections:
        rejection_lines = []
        for item in recent_rejections:
            tags = ", ".join(item.reason_tags) if item.reason_tags else "no tags"
            title = item.job_title or f"Job #{item.job_id}"
            company = f" at {item.company}" if item.company else ""
            note_part = f" | Note: {item.note}" if item.note else ""
            rejection_lines.append(f"- {title}{company}: [{tags}]{note_part}")
        rejection_block = "\n".join(rejection_lines)
    else:
        rejection_block = "None recorded yet."

    profile_block = ""
    if profile is not None and (profile.experience or profile.education or profile.skills):
        roles = "; ".join(f"{e.title} at {e.company}" for e in profile.experience) or "None"
        edus = "; ".join(f"{ed.degree} {ed.area} ({ed.institution})".strip() for ed in profile.education) or "None"
        skills = ", ".join(profile.skills) or "None"
        profile_block = (
            f"\nCandidate Profile:\n"
            f"- Past roles: {roles}\n"
            f"- Education: {edus}\n"
            f"- Skills: {skills}\n"
        )

    user_prompt = (
        f"Job Posting:\n"
        f"- Title: {job.title}\n"
        f"- Company: {job.company or 'Unknown'}\n"
        f"- Location: {job.location_raw or 'Unknown'}\n"
        f"- Employment type: {job.employment_type or 'Unspecified'}\n"
        f"- Hourly pay: {pay_str}\n"
        f"- Weekly hours: {hours_str}\n"
        f"- Projected monthly take-home: {monthly_str}\n"
        f"- Estimated drive time: {drive_str}\n"
        f"- Description:\n{(job.description or 'No description provided.')[:3500]}\n"
        f"{profile_block}\n"
        f"User Constraints & Weights:\n"
        f"- Min hourly pay: ${prefs.min_hourly_pay:.2f}/hr\n"
        f"- Target weekly hours: {prefs.min_hours_per_week:.0f}-{prefs.max_hours_per_week:.0f} hrs/wk\n"
        f"- Min monthly take-home: ${prefs.min_monthly_take_home:.2f}\n"
        f"- Drive time window: {prefs.min_drive_minutes}-{prefs.max_drive_minutes} min\n"
        f"- Weights: pay={prefs.score_weights.take_home_pay}, "
        f"enjoyability={prefs.score_weights.enjoyability}, "
        f"travel={prefs.score_weights.travel_distance}, "
        f"privacy={prefs.score_weights.privacy_odds}, "
        f"networking={prefs.score_weights.networking}\n\n"
        f"Recent 'No + Why' Rejections:\n"
        f"{rejection_block}\n"
    )
    return (system_prompt, user_prompt)


def _heuristic_enrichment(
    job: JobRecord,
    prefs: UserPreferences,
    recent_rejections: list[RejectionRecord],
) -> EnrichmentResult:
    """Produce a deterministic heuristic enrichment when no LLM API key is configured."""
    text = f"{job.title}\n{job.description or ''}".lower()

    if job.monthly_net_max is not None and prefs.min_monthly_take_home > 0:
        ratio = job.monthly_net_max / prefs.min_monthly_take_home
        pay_score = _clamp_score(4.0 + ratio * 3.5)
    elif job.hourly_max is not None or job.hourly_min is not None:
        hourly = job.hourly_max if job.hourly_max is not None else job.hourly_min
        assert hourly is not None
        ratio = hourly / max(prefs.min_hourly_pay, 1.0)
        pay_score = _clamp_score(4.0 + ratio * 3.5)
    else:
        pay_score = 5.0

    if job.drive_minutes is not None:
        span = max(prefs.max_drive_minutes - prefs.min_drive_minutes, 1)
        pos = (job.drive_minutes - prefs.min_drive_minutes) / span
        travel_score = _clamp_score(9.5 - abs(pos - 0.35) * 4.5)
    else:
        travel_score = 5.0

    quiet_hits = sum(1 for kw in _QUIET_SIGNALS if kw in text)
    noisy_hits = sum(1 for kw in _NOISY_SIGNALS if kw in text)
    privacy_score = _clamp_score(6.0 + quiet_hits * 1.1 - noisy_hits * 1.4)

    net_hits = sum(1 for kw in _NETWORKING_SIGNALS if kw in text)
    networking_score = _clamp_score(4.5 + net_hits * 1.2)

    enjoyability_score = _clamp_score(5.5 + quiet_hits * 0.8 + net_hits * 0.4 - noisy_hits * 1.0)

    fit_score = _weighted_average(
        pay_score,
        enjoyability_score,
        travel_score,
        privacy_score,
        networking_score,
        prefs.score_weights,
    )

    company_label = job.company or "this employer"
    pay_note = (
        f"Pay is listed around ${job.hourly_min or job.hourly_max:.2f}/hr."
        if (job.hourly_min is not None or job.hourly_max is not None)
        else "Pay is unlisted in the posting."
    )
    hours_note = (
        f"Schedule mentions {job.hours_per_week_min or job.hours_per_week_max:.0f} hrs/week."
        if (job.hours_per_week_min is not None or job.hours_per_week_max is not None)
        else "Weekly hours are not explicitly stated."
    )
    day_to_day = _summarize_description_for_card(job, company_label)

    if quiet_hits > noisy_hits:
        privacy_note = "Signals independent or back-office workflow with lower crowd pressure."
    elif noisy_hits > 0:
        privacy_note = "Contains customer-facing or high-volume signals that may reduce privacy."
    else:
        privacy_note = "Moderate autonomy; verify supervision style and workspace layout."

    if net_hits > 0:
        networking_note = "Setting offers steady exposure to peers, staff, or local professionals."
    else:
        networking_note = "Likely routine shift work with limited built-in networking upside."

    rejection_note = ""
    if recent_rejections:
        rejection_note = f" Checked against {len(recent_rejections)} recent rejection notes."

    people_score = max(1, min(10, int(round(11.0 - privacy_score))))
    req_match = re.search(
        r"(?:requirements|qualifications|must have|what you need)\s*:?\s*(.+)",
        job.description or "",
        re.IGNORECASE | re.DOTALL,
    )
    if req_match:
        req_clean = re.sub(r"[#*_`>\[\]]+", " ", req_match.group(1))
        req_clean = re.sub(r"\s+", " ", req_clean).replace("\u2014", ", ").strip()
        req_sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", req_clean) if len(s.strip()) >= 15]
        ai_requirements = " ".join(req_sents[:2])[:220] if req_sents else "No specific certifications or prior experience listed."
    else:
        ai_requirements = "No specific certifications or prior experience listed."

    return EnrichmentResult(
        ai_day_to_day=day_to_day,
        ai_privacy_note=privacy_note,
        ai_networking_note=networking_note,
        ai_requirements=ai_requirements,
        ai_people_score=people_score,
        ai_fit_score=fit_score,
        take_home_pay=pay_score,
        enjoyability=enjoyability_score,
        travel_distance=travel_score,
        privacy_odds=privacy_score,
        networking=networking_score,
        notes=f"Heuristic pre-score (no LLM key configured).{rejection_note}",
    )


def _summarize_description_for_card(job: JobRecord, company_label: str) -> str:
    """Build a 1 to 3 sentence plain-English overview from the posting description."""
    raw = (job.description or "").strip()
    if raw:
        # Prefer duties/responsibilities section over intro/pay/benefits boilerplate
        duty_match = re.search(
            r"(?:responsibilities|what you(?:'ll| will) do|duties|job summary|position summary|day in the life)\s*:?\s*(.+)",
            raw,
            re.IGNORECASE | re.DOTALL,
        )
        source_text = duty_match.group(1) if duty_match else raw
        cleaned = re.sub(r"[#*_`>\[\]]+", " ", source_text)
        cleaned = re.sub(r"\s+", " ", cleaned).replace("\u2014", ", ").strip()
        skip_markers = (
            "hourly wage",
            "actual hourly rate",
            "equal opportunity",
            "we offer competitive",
            "401k",
            "benefits include",
            "click here",
        )
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", cleaned)
            if len(s.strip()) >= 25 and not any(m in s.lower() for m in skip_markers)
        ]
        if sentences:
            picked = " ".join(sentences[:2])
            if job.title.lower() not in picked.lower():
                picked = f"{job.title} at {company_label}. {picked}"
            if len(picked) > 280:
                picked = picked[:277].rsplit(" ", 1)[0].rstrip(",;:") + "..."
            return picked
    emp = (job.employment_type or "Role").strip()
    return f"{emp} {job.title} role at {company_label}. Open the posting for the full list of daily duties."


def _coerce_llm_enrichment(payload: dict[str, Any], weights: ScoreWeights) -> EnrichmentResult:
    """Normalize and validate an LLM JSON dictionary into an EnrichmentResult."""
    if not payload.keys() & {*EnrichmentResult.model_fields, "qualified"} - {"notes"}:
        raise ValueError("The AI reply holds no scores.")
    pay = _clamp_score(float(payload.get("take_home_pay", 5.0)))
    enjoy = _clamp_score(float(payload.get("enjoyability", 5.0)))
    travel = _clamp_score(float(payload.get("travel_distance", 5.0)))
    privacy = _clamp_score(float(payload.get("privacy_odds", 5.0)))
    net = _clamp_score(float(payload.get("networking", 5.0)))
    raw_fit = payload.get("ai_fit_score")
    fit = _clamp_score(float(raw_fit)) if raw_fit is not None else _weighted_average(
        pay, enjoy, travel, privacy, net, weights
    )
    raw_people = payload.get("ai_people_score")
    if raw_people is not None:
        try:
            people_score = max(1, min(10, int(round(float(raw_people)))))
        except (TypeError, ValueError, OverflowError):
            people_score = max(1, min(10, int(round(11.0 - privacy))))
    else:
        people_score = max(1, min(10, int(round(11.0 - privacy))))

    return EnrichmentResult(
        ai_day_to_day=plain_text(payload.get("ai_day_to_day")) or "No summary returned.",
        ai_privacy_note=plain_text(payload.get("ai_privacy_note")) or "No privacy note returned.",
        ai_networking_note=plain_text(payload.get("ai_networking_note"))
        or "No networking note returned.",
        ai_requirements=plain_text(payload.get("ai_requirements"))
        or "None listed (entry-level).",
        ai_people_score=people_score,
        ai_fit_score=fit,
        take_home_pay=pay,
        enjoyability=enjoy,
        travel_distance=travel,
        privacy_odds=privacy,
        networking=net,
        notes=plain_text(payload.get("notes")),
    )


def enrich_job(
    conn: sqlite3.Connection,
    job_id: int,
    llm_client: LLMClient,
) -> JobRecord | None:
    """Enrich a job and seed its pre-score row. Return None if it was deleted meanwhile."""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError(f"Job {job_id} does not exist")

    prefs = get_user_preferences(conn)
    profile = get_master_profile(conn)
    recent_rejections = list_recent_rejections(conn, limit=15)

    qualified = True
    disqualifier_reason = ""
    result: EnrichmentResult | None = None
    if llm_client.is_configured:
        system_prompt, user_prompt = build_enrichment_prompt(job, prefs, recent_rejections, profile=profile)
        try:
            payload = llm_client.complete_json(system_prompt, user_prompt)
            result = _coerce_llm_enrichment(payload, prefs.score_weights)
        except (LLMError, TypeError, ValueError, OverflowError) as exc:
            llm_client.last_error = (
                str(exc) if isinstance(exc, LLMError) else "The AI sent scores Selkie could not read."
            )
            if job.ai_day_to_day and not job.ai_day_to_day.startswith(AI_FAILED_PREFIX):
                return job
            result = _heuristic_enrichment(job, prefs, recent_rejections)
            result.ai_day_to_day = f"{AI_FAILED_PREFIX} {llm_client.last_error} {result.ai_day_to_day}"
        else:
            if payload.get("qualified") is False:
                qualified = False
                disqualifier_reason = (
                    plain_text(payload.get("disqualifier_reason"))
                    or "Requires credentials or experience not in profile"
                )
    if result is None:
        result = _heuristic_enrichment(job, prefs, recent_rejections)

    updated = update_job_enrichment(
        conn,
        job_id=job_id,
        ai_day_to_day=result.ai_day_to_day,
        ai_privacy_note=result.ai_privacy_note,
        ai_networking_note=result.ai_networking_note,
        ai_fit_score=result.ai_fit_score,
        ai_requirements=result.ai_requirements,
        ai_people_score=result.ai_people_score,
    )
    if updated is None:
        return None

    seed_pre_job_score(
        conn,
        job_id=job_id,
        score=JobScoreInput(
            phase="pre",
            take_home_pay=result.take_home_pay,
            enjoyability=result.enjoyability,
            travel_distance=result.travel_distance,
            privacy_odds=result.privacy_odds,
            networking=result.networking,
            notes=result.notes,
        ),
        weights=prefs.score_weights,
    )
    if not qualified and updated.status == "queued":
        record_rejection(
            conn,
            job_id,
            RejectionInput(reason_tags=["Unqualified"], note=disqualifier_reason),
        )
        refreshed = get_job(conn, job_id)
        if refreshed is not None:
            return refreshed
    return updated
