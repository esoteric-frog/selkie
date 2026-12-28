"""Tests for the job ranking equation (effective pay, commute, enjoyability)."""

from __future__ import annotations

import pytest

from selkie.models import JobRecord, UserPreferences
from selkie.services.scoring import compute_job_rank


def test_rank_equation_orders_pt_and_ft_by_effective_hourly() -> None:
    prefs = UserPreferences()
    job_a = JobRecord(
        title="Part-Time A",
        employment_type="parttime",
        hourly_min=18.0,
        hourly_max=18.0,
        drive_minutes=10.0,
        user_enjoyability=7.0,
    )
    job_b = JobRecord(
        title="Full-Time B",
        employment_type="fulltime",
        hourly_min=22.0,
        hourly_max=22.0,
        drive_minutes=10.0,
        user_enjoyability=7.0,
    )
    job_c = JobRecord(
        title="Part-Time C",
        employment_type="parttime",
        hourly_min=24.0,
        hourly_max=24.0,
        drive_minutes=10.0,
        user_enjoyability=7.0,
    )

    ra = compute_job_rank(job_a, prefs)
    rb = compute_job_rank(job_b, prefs)
    rc = compute_job_rank(job_c, prefs)

    assert rc.final_score > rb.final_score > ra.final_score
    assert rb.is_full_time is True
    assert rc.is_full_time is False
    assert rc.quadrant == "sweet_spot"


def test_rank_equation_closer_commute_strictly_better() -> None:
    prefs = UserPreferences()
    close_job = JobRecord(
        title="Close",
        hourly_min=20.0,
        drive_minutes=4.0,
        user_enjoyability=7.0,
    )
    mid_job = JobRecord(
        title="Mid",
        hourly_min=20.0,
        drive_minutes=18.0,
        user_enjoyability=7.0,
    )
    far_job = JobRecord(
        title="Far",
        hourly_min=20.0,
        drive_minutes=45.0,
        user_enjoyability=7.0,
    )

    r_close = compute_job_rank(close_job, prefs)
    r_mid = compute_job_rank(mid_job, prefs)
    r_far = compute_job_rank(far_job, prefs)

    assert r_close.commute_score == 10.0
    assert r_far.commute_score == 0.0
    assert r_close.final_score > r_mid.final_score > r_far.final_score


def test_rank_equation_low_enjoyability_drags_down_high_pay() -> None:
    prefs = UserPreferences()
    miserable = JobRecord(
        title="Miserable High Pay",
        employment_type="fulltime",
        hourly_min=28.0,
        drive_minutes=15.0,
        user_enjoyability=2.0,
    )
    fun_close = JobRecord(
        title="Fun Close PT",
        employment_type="parttime",
        hourly_min=17.0,
        drive_minutes=6.0,
        user_enjoyability=9.0,
    )

    r_mis = compute_job_rank(miserable, prefs)
    r_fun = compute_job_rank(fun_close, prefs)

    assert r_mis.enjoy_multiplier == pytest.approx(0.6)
    assert r_fun.enjoy_multiplier == pytest.approx(1.0)
    assert r_fun.final_score > r_mis.final_score
    assert r_mis.quadrant == "value_low_fun"
    assert r_fun.quadrant == "sweet_spot"


def test_rank_equation_midpoint_and_missing_estimates() -> None:
    prefs = UserPreferences(min_hourly_pay=15.0, full_time_min_hourly_pay=21.0)
    ranged = JobRecord(
        title="Ranged",
        hourly_min=18.0,
        hourly_max=22.0,
        drive_minutes=10.0,
        user_enjoyability=6.0,
    )
    missing = JobRecord(
        title="Missing Data FT",
        employment_type="fulltime",
        user_enjoyability=6.0,
    )

    r_ranged = compute_job_rank(ranged, prefs)
    r_missing = compute_job_rank(missing, prefs)

    assert r_ranged.hourly_rate == pytest.approx(20.0)
    assert r_ranged.is_estimated is False
    assert r_missing.hourly_rate == pytest.approx(21.0)
    assert r_missing.drive_minutes == pytest.approx(25.0)
    assert r_missing.pay_estimated is True
    assert r_missing.drive_estimated is True
    assert r_missing.is_estimated is True
