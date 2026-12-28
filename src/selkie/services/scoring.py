"""Pre-application and post-interview weighted job scoring and comparison board."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import Any

from selkie.models import JobRecord, JobScoreInput, ScoreWeights, UserPreferences


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _clamp_1_to_10(value: float) -> float:
    return round(max(1.0, min(10.0, value)), 2)


def convert_raw_sighting_odds_to_privacy_score(odds_1_to_10: float) -> float:
    """Convert raw odds of seeing someone you know (1-10) into privacy score (higher = better)."""
    return _clamp_1_to_10(11.0 - odds_1_to_10)


def compute_weighted_score(score: JobScoreInput, weights: ScoreWeights) -> float:
    """Compute a 1-to-10 weighted average across the five evaluation dimensions."""
    total_weight = (
        weights.take_home_pay
        + weights.enjoyability
        + weights.travel_distance
        + weights.privacy_odds
        + weights.networking
    )
    if total_weight <= 0:
        avg = (
            score.take_home_pay
            + score.enjoyability
            + score.travel_distance
            + score.privacy_odds
            + score.networking
        ) / 5.0
        return _clamp_1_to_10(avg)

    weighted = (
        score.take_home_pay * weights.take_home_pay
        + score.enjoyability * weights.enjoyability
        + score.travel_distance * weights.travel_distance
        + score.privacy_odds * weights.privacy_odds
        + score.networking * weights.networking
    ) / total_weight
    return _clamp_1_to_10(weighted)


def _row_to_score_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["job_id"],
        "phase": row["phase"],
        "take_home_pay": row["take_home_pay"],
        "enjoyability": row["enjoyability"],
        "travel_distance": row["travel_distance"],
        "privacy_odds": row["privacy_odds"],
        "networking": row["networking"],
        "weighted_total": row["weighted_total"],
        "notes": row["notes"],
        "updated_at": row["updated_at"],
    }


def upsert_job_score(
    conn: sqlite3.Connection,
    job_id: int,
    score: JobScoreInput,
    weights: ScoreWeights,
) -> dict[str, Any]:
    """Insert or update a pre or post rubric score row with computed weighted_total."""
    weighted_total = compute_weighted_score(score, weights)
    now = _utc_now()

    with conn:
        conn.execute(
            """
            INSERT INTO job_scores (
                job_id, phase, take_home_pay, enjoyability, travel_distance,
                privacy_odds, networking, weighted_total, notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, phase) DO UPDATE SET
                take_home_pay = excluded.take_home_pay,
                enjoyability = excluded.enjoyability,
                travel_distance = excluded.travel_distance,
                privacy_odds = excluded.privacy_odds,
                networking = excluded.networking,
                weighted_total = excluded.weighted_total,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                score.phase,
                score.take_home_pay,
                score.enjoyability,
                score.travel_distance,
                score.privacy_odds,
                score.networking,
                weighted_total,
                score.notes,
                now,
            ),
        )

    row = conn.execute(
        "SELECT * FROM job_scores WHERE job_id = ? AND phase = ?",
        (job_id, score.phase),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Failed to read job_scores row for job {job_id} ({score.phase})")
    return _row_to_score_dict(row)


def get_job_scores(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    """Return pre score, post score, and post-minus-pre delta for a job."""
    rows = conn.execute(
        "SELECT * FROM job_scores WHERE job_id = ?",
        (job_id,),
    ).fetchall()

    pre_dict: dict[str, Any] | None = None
    post_dict: dict[str, Any] | None = None
    for row in rows:
        item = _row_to_score_dict(row)
        if row["phase"] == "pre":
            pre_dict = item
        elif row["phase"] == "post":
            post_dict = item

    delta: float | None = None
    if (
        pre_dict is not None
        and post_dict is not None
        and pre_dict["weighted_total"] is not None
        and post_dict["weighted_total"] is not None
    ):
        delta = round(float(post_dict["weighted_total"]) - float(pre_dict["weighted_total"]), 2)

    return {
        "pre": pre_dict,
        "post": post_dict,
        "delta": delta,
    }


def get_comparison_board(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return non-rejected jobs ranked descending by effective score (post else pre)."""
    rows = conn.execute(
        """
        SELECT
            j.id AS job_id,
            j.title,
            j.company,
            j.status,
            j.monthly_net_min,
            j.monthly_net_max,
            j.drive_minutes,
            pre.weighted_total AS pre_score,
            post.weighted_total AS post_score
        FROM jobs j
        LEFT JOIN job_scores pre
            ON pre.job_id = j.id AND pre.phase = 'pre'
        LEFT JOIN job_scores post
            ON post.job_id = j.id AND post.phase = 'post'
        WHERE j.status NOT IN ('rejected', 'archived')
        """
    ).fetchall()

    board: list[dict[str, Any]] = []
    for row in rows:
        pre_score = float(row["pre_score"]) if row["pre_score"] is not None else None
        post_score = float(row["post_score"]) if row["post_score"] is not None else None
        effective_score = post_score if post_score is not None else pre_score
        delta = (
            round(post_score - pre_score, 2)
            if pre_score is not None and post_score is not None
            else None
        )
        board.append(
            {
                "job_id": row["job_id"],
                "title": row["title"],
                "company": row["company"],
                "status": row["status"],
                "monthly_net_min": row["monthly_net_min"],
                "monthly_net_max": row["monthly_net_max"],
                "drive_minutes": row["drive_minutes"],
                "pre_score": pre_score,
                "post_score": post_score,
                "delta": delta,
                "effective_score": effective_score,
            }
        )

    board.sort(
        key=lambda item: (
            item["effective_score"] is not None,
            item["effective_score"] if item["effective_score"] is not None else -1.0,
            -item["job_id"],
        ),
        reverse=True,
    )
    return board


_DEFAULT_DRIVE_MINUTES = 25.0


def _clamp_0_to_10(value: float) -> float:
    return max(0.0, min(10.0, value))


@dataclass(frozen=True)
class JobRankResult:
    """Computed ranking equation breakdown for a single job."""

    final_score: float
    value_score: float
    pay_score: float
    commute_score: float
    enjoy_score: float
    enjoy_multiplier: float
    hourly_rate: float
    effective_hourly: float
    drive_minutes: float
    is_full_time: bool
    pay_estimated: bool
    drive_estimated: bool
    enjoy_estimated: bool
    quadrant: str

    @property
    def is_estimated(self) -> bool:
        return self.pay_estimated or self.drive_estimated


def compute_job_rank(job: JobRecord, prefs: UserPreferences) -> JobRankResult:
    """Compute the 0-100 job ranking score from effective pay, commute, and enjoyability."""
    is_full_time = job.is_full_time
    shift_hours = 8.0 if is_full_time else 5.0

    pay_estimated = False
    if job.hourly_min is not None and job.hourly_max is not None:
        hourly_rate = (float(job.hourly_min) + float(job.hourly_max)) / 2.0
    elif job.hourly_min is not None:
        hourly_rate = float(job.hourly_min)
    elif job.hourly_max is not None:
        hourly_rate = float(job.hourly_max)
    else:
        hourly_rate = (
            float(prefs.full_time_min_hourly_pay)
            if is_full_time
            else float(prefs.min_hourly_pay)
        )
        pay_estimated = True

    drive_estimated = job.drive_minutes is None
    drive_minutes = max(
        0.0,
        float(job.drive_minutes) if job.drive_minutes is not None else _DEFAULT_DRIVE_MINUTES,
    )

    round_trip_hours = (2.0 * drive_minutes) / 60.0
    effective_hourly = hourly_rate * shift_hours / (shift_hours + round_trip_hours)

    pay_score = _clamp_0_to_10((effective_hourly - 10.0) / 2.0)
    commute_score = _clamp_0_to_10((45.0 - drive_minutes) / 40.0 * 10.0)

    enjoy_estimated = job.user_enjoyability is None
    enjoy_score = (
        max(1.0, min(10.0, float(job.user_enjoyability)))
        if job.user_enjoyability is not None
        else 5.0
    )

    w_pay = max(0.0, float(prefs.rank_pay_weight))
    w_enjoy = max(0.0, float(prefs.rank_enjoy_weight))
    w_commute = max(0.0, float(prefs.rank_commute_weight))
    w_total = w_pay + w_enjoy + w_commute
    if w_total <= 0.0:
        w_pay, w_enjoy, w_commute, w_total = 0.45, 0.35, 0.20, 1.0

    w_val = w_pay + w_commute
    value_score = (
        (w_pay * pay_score + w_commute * commute_score) / w_val
        if w_val > 0.0
        else 5.0
    )

    base_score = (
        w_pay * pay_score + w_enjoy * enjoy_score + w_commute * commute_score
    ) / w_total
    enjoy_multiplier = 1.0 if enjoy_score >= 4.0 else (0.2 + 0.2 * enjoy_score)
    final_score = round(base_score * enjoy_multiplier * 10.0, 1)

    if value_score >= 5.0 and enjoy_score >= 5.0:
        quadrant = "sweet_spot"
    elif value_score < 5.0 and enjoy_score >= 5.0:
        quadrant = "fun_lower_value"
    elif value_score >= 5.0 and enjoy_score < 5.0:
        quadrant = "value_low_fun"
    else:
        quadrant = "backup"

    return JobRankResult(
        final_score=final_score,
        value_score=round(value_score, 2),
        pay_score=round(pay_score, 2),
        commute_score=round(commute_score, 2),
        enjoy_score=round(enjoy_score, 1),
        enjoy_multiplier=round(enjoy_multiplier, 2),
        hourly_rate=round(hourly_rate, 2),
        effective_hourly=round(effective_hourly, 2),
        drive_minutes=round(drive_minutes, 1),
        is_full_time=is_full_time,
        pay_estimated=pay_estimated,
        drive_estimated=drive_estimated,
        enjoy_estimated=enjoy_estimated,
        quadrant=quadrant,
    )
