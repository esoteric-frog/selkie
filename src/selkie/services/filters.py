"""Pay projections and hard preference filtering for discovered jobs."""

from __future__ import annotations

import re

from selkie.models import AvoidZone, JobFilterResult, JobRecord, MasterProfile, UserPreferences
from selkie.services.geo import check_avoid_zones

WEEKS_PER_MONTH = 4.3333
FULL_TIME_MIN_HOURLY_PAY = 21.0
FULL_TIME_DEFAULT_HOURS = 40.0


_CREDENTIAL_GATES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Medical/nursing license", re.compile(r"\b(?:registered nurse|rn|lpn|lvn|cna|nurse practitioner|physician assistant|phlebotomist|paramedic|emt|pharmacist|pharmd|md/do|md\s+(?:degree|license|required)|medical (?:degree|license)|dds|dmd|veterinarian|dental hygienist|respiratory therapist|physical therapist|occupational therapist|speech[\s-]language pathologist|radiologic|ct/x-ray|x-ray technologist|mri technologist|ultrasound technologist|sonographer|surgical technologist)\b", re.IGNORECASE)),
    ("Commercial driver license (CDL)", re.compile(r"\b(?:cdl[\s-]?[ab]?|commercial driver'?s? license)\b", re.IGNORECASE)),
    ("CPA / legal / real estate / cosmetology license", re.compile(r"\b(?:cpa|licensed attorney|attorney license|juris doctor|bar admission|cosmetology license|barber license|esthetician license|real estate license|licensed electrician|licensed plumber|journeyman)\b", re.IGNORECASE)),
    ("College degree required", re.compile(r"\b(?:bachelor'?s?|master'?s?|mba|phd|doctorate)\s+(?:degree\s+)?(?:is\s+)?required\b|\brequired\s*:\s*(?:bachelor'?s?|master'?s?|mba|phd)\b", re.IGNORECASE)),
    ("Multi-year specialized experience required", re.compile(r"\b(?:[3-9]|1\d)\+?\s+years?\s+(?:of\s+)?(?:relevant\s+|direct\s+|related\s+|proven\s+|professional\s+)?experience\s+(?:is\s+)?required\b|\bminimum\s+(?:of\s+)?(?:[3-9]|1\d)\+?\s+years?\s+(?:of\s+)?experience\b", re.IGNORECASE)),
)


_ATTORNEY_TITLE_RE = re.compile(
    r"\battorney\b(?!\s+(?:office|assistant|support|team))", re.IGNORECASE
)


_NOT_ASKED_BEFORE_RE = re.compile(
    r"(?:\bno|(?:\bnot|n't)\s+(?:need|require|ask\s+for)[sd]?)\s+"
    r"(?:(?:a|an|the|any)\s+)?(?:[\w'-]+\s+(?:or|nor)\s+(?:a\s+)?)?$",
    re.IGNORECASE,
)
_NOT_ASKED_AFTER_RE = re.compile(
    r"\s*(?:(?:degree|license|certification)\s+)?(?:(?:is|are)\s+)?not\s+(?:required|needed|necessary)\b",
    re.IGNORECASE,
)
_COWORKER_BEFORE_RE = re.compile(
    r"\b(?:support|assist|help|work\s+(?:with|alongside)|report\s+to)(?:s|ing)?\s+(?:our|the)\s+$",
    re.IGNORECASE,
)


def _asks_applicant(match: re.Match[str]) -> bool:
    """False when the posting waives the credential or names a coworker who holds it."""
    text, start = match.string, match.start()
    return not (
        _NOT_ASKED_BEFORE_RE.search(text, 0, start)
        or _NOT_ASKED_AFTER_RE.match(text, match.end())
        or _COWORKER_BEFORE_RE.search(text, 0, start)
    )


def _profile_credential_text(profile: MasterProfile) -> str:
    parts = [
        profile.summary,
        " ".join(profile.skills),
        " ".join(f"{e.title} {e.company} {' '.join(e.highlights)}" for e in profile.experience),
        " ".join(f"{ed.degree} {ed.area} {ed.institution}" for ed in profile.education),
    ]
    return " ".join(parts).lower()


def check_unmet_credentials(job: JobRecord, profile: MasterProfile) -> str | None:
    """Return a disqualifier reason if the job requires a license, degree, or experience not in profile."""
    profile_text = _profile_credential_text(profile)
    haystack = f"{job.title}\n{job.description or ''}"
    for label, pattern in _CREDENTIAL_GATES:
        match = next(filter(_asks_applicant, pattern.finditer(haystack)), None)
        if match is None and label.startswith("CPA"):
            match = _ATTORNEY_TITLE_RE.search(job.title)
        if match is not None and match.group(0).lower() not in profile_text:
            return f"Requires credential or experience not in profile ({label}: {match.group(0)})"
    return None


def compute_pay_projections(
    hourly_min: float | None,
    hourly_max: float | None,
    hours_min: float | None,
    hours_max: float | None,
    effective_tax_rate: float,
    default_hours_min: float | None = None,
    default_hours_max: float | None = None,
) -> dict[str, float | None]:
    """Compute weekly gross and monthly net pay projections rounded to two decimals."""
    empty: dict[str, float | None] = {
        "weekly_gross_min": None,
        "weekly_gross_max": None,
        "monthly_net_min": None,
        "monthly_net_max": None,
    }
    if hourly_min is None and hourly_max is None:
        return empty

    pay_min = hourly_min if hourly_min is not None else hourly_max
    pay_max = hourly_max if hourly_max is not None else hourly_min
    assert pay_min is not None and pay_max is not None

    if hours_min is None and hours_max is None:
        hrs_min = default_hours_min if default_hours_min is not None else default_hours_max
        hrs_max = default_hours_max if default_hours_max is not None else default_hours_min
    else:
        hrs_min = hours_min if hours_min is not None else hours_max
        hrs_max = hours_max if hours_max is not None else hours_min

    if hrs_min is None or hrs_max is None:
        return empty

    net_factor = 1.0 - effective_tax_rate
    weekly_gross_min = round(pay_min * hrs_min, 2)
    weekly_gross_max = round(pay_max * hrs_max, 2)
    monthly_net_min = round(pay_min * hrs_min * WEEKS_PER_MONTH * net_factor, 2)
    monthly_net_max = round(pay_max * hrs_max * WEEKS_PER_MONTH * net_factor, 2)

    return {
        "weekly_gross_min": weekly_gross_min,
        "weekly_gross_max": weekly_gross_max,
        "monthly_net_min": monthly_net_min,
        "monthly_net_max": monthly_net_max,
    }


def blocked_title_word(title: str, words: list[str]) -> str | None:
    """Return the first blocked word or phrase found as a whole word in the text."""
    for word in words:
        term = re.sub(r"^\s*(?:[-*]\s+|[•‣◦·]|\d+[.)]\s+)", "", word).strip()
        stem, ending = term, "s?"
        if term.lower().endswith(("s", "x", "z", "ch", "sh")):
            ending = "(?:e?s)?"
        elif re.search(r"[^aeiou\W]y$", term, re.IGNORECASE):
            stem, ending = term[:-1], "(?:ys?|ies)"
        body = r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s-]+", stem))
        if term and re.search(rf"(?<!\w){body}{ending}(?!\w)", title, re.IGNORECASE):
            return term
    return None


def blocked_word_reasons(job: JobRecord, prefs: UserPreferences) -> list[str]:
    """Return why the user's dealbreakers or blocked title words reject this job."""
    haystack = f"{job.title}\n{job.company or ''}\n{job.description or ''}"
    reasons = [
        f"Matches dealbreaker: {term}"
        for keyword in prefs.dealbreakers
        if (term := blocked_title_word(haystack, [keyword])) is not None
    ]
    blocked = blocked_title_word(job.title, prefs.title_dealbreakers)
    if blocked is not None:
        reasons.append(f"Job title has blocked word: {blocked}")
    return reasons


def location_reasons(
    drive_minutes: float | None, avoid_zone_hit: str | None, prefs: UserPreferences
) -> list[str]:
    """Return why the job's drive time or place rejects it."""
    reasons: list[str] = []
    if drive_minutes is not None:
        if drive_minutes < prefs.min_drive_minutes:
            reasons.append(
                f"Drive time {drive_minutes:.1f} min is under {prefs.min_drive_minutes} min minimum"
            )
        elif drive_minutes > prefs.max_drive_minutes:
            reasons.append(
                f"Drive time {drive_minutes:.1f} min exceeds {prefs.max_drive_minutes} min maximum"
            )
    if avoid_zone_hit is not None:
        reasons.append(f"Inside avoid zone: {avoid_zone_hit}")
    return reasons


def evaluate_job_against_preferences(
    job: JobRecord,
    prefs: UserPreferences,
    avoid_zones: list[AvoidZone],
    profile: MasterProfile | None = None,
) -> JobFilterResult:
    """Evaluate a job against hard user constraints without rejecting on missing data."""
    rejection_reasons: list[str] = []

    missing_pay = job.hourly_min is None and job.hourly_max is None
    missing_hours = job.hours_per_week_min is None and job.hours_per_week_max is None

    confirmed_hrs_min = (
        job.hours_per_week_min if job.hours_per_week_min is not None else job.hours_per_week_max
    )
    confirmed_hrs_max = (
        job.hours_per_week_max if job.hours_per_week_max is not None else job.hours_per_week_min
    )
    is_full_time = job.is_full_time

    if is_full_time and missing_hours:
        default_hrs_min: float | None = FULL_TIME_DEFAULT_HOURS
        default_hrs_max: float | None = FULL_TIME_DEFAULT_HOURS
    elif missing_hours:
        default_hrs_min = prefs.min_hours_per_week
        default_hrs_max = prefs.max_hours_per_week
    else:
        default_hrs_min = None
        default_hrs_max = None

    projections = compute_pay_projections(
        hourly_min=job.hourly_min,
        hourly_max=job.hourly_max,
        hours_min=job.hours_per_week_min,
        hours_max=job.hours_per_week_max,
        effective_tax_rate=prefs.effective_tax_rate,
        default_hours_min=default_hrs_min,
        default_hours_max=default_hrs_max,
    )

    if not missing_pay:
        confirmed_hourly_max = job.hourly_max if job.hourly_max is not None else job.hourly_min
        assert confirmed_hourly_max is not None
        if is_full_time:
            ft_floor = max(prefs.min_hourly_pay, prefs.full_time_min_hourly_pay)
            if confirmed_hourly_max < ft_floor:
                rejection_reasons.append(
                    f"Full-time hourly pay ${confirmed_hourly_max:.2f} below ${ft_floor:.2f} full-time minimum"
                )
        elif confirmed_hourly_max < prefs.min_hourly_pay:
            rejection_reasons.append(
                f"Hourly pay ${confirmed_hourly_max:.2f} below ${prefs.min_hourly_pay:.2f} minimum"
            )

    if not missing_hours and not is_full_time:
        assert confirmed_hrs_min is not None and confirmed_hrs_max is not None
        if confirmed_hrs_min > prefs.max_hours_per_week:
            rejection_reasons.append(
                f"Minimum hours {confirmed_hrs_min:.1f}/wk exceeds {prefs.max_hours_per_week:.1f}/wk max"
            )
        if confirmed_hrs_max < prefs.min_hours_per_week:
            rejection_reasons.append(
                f"Maximum hours {confirmed_hrs_max:.1f}/wk below {prefs.min_hours_per_week:.1f}/wk min"
            )

    if not missing_pay and not missing_hours:
        monthly_net_max = projections["monthly_net_max"]
        if monthly_net_max is not None and monthly_net_max < prefs.min_monthly_take_home:
            rejection_reasons.append(
                f"Monthly net ${monthly_net_max:.2f} below ${prefs.min_monthly_take_home:.2f} floor"
            )

    avoid_zone_hit = job.avoid_zone_hit
    if job.lat is not None and job.lng is not None:
        avoid_zone_hit = check_avoid_zones(job.lat, job.lng, avoid_zones)
    rejection_reasons.extend(location_reasons(job.drive_minutes, avoid_zone_hit, prefs))

    rejection_reasons.extend(blocked_word_reasons(job, prefs))

    if profile is not None:
        cred_reason = check_unmet_credentials(job, profile)
        if cred_reason is not None:
            rejection_reasons.append(cred_reason)

    return JobFilterResult(
        accepted=len(rejection_reasons) == 0,
        rejection_reasons=rejection_reasons,
        missing_pay=missing_pay,
        missing_hours=missing_hours,
        weekly_gross_min=projections["weekly_gross_min"],
        weekly_gross_max=projections["weekly_gross_max"],
        monthly_net_min=projections["monthly_net_min"],
        monthly_net_max=projections["monthly_net_max"],
        avoid_zone_hit=avoid_zone_hit,
    )
