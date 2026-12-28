"""Tests for pay projections and preference filtering."""

from __future__ import annotations

import pytest

from selkie.models import AvoidZone, JobRecord, UserPreferences
from selkie.services.filters import (
    WEEKS_PER_MONTH,
    compute_pay_projections,
    evaluate_job_against_preferences,
)


def _base_prefs() -> UserPreferences:
    return UserPreferences(
        home_address="Portland, ME",
        home_lat=43.6591,
        home_lng=-70.2568,
        min_drive_minutes=15,
        max_drive_minutes=60,
        min_hourly_pay=15.0,
        min_hours_per_week=10.0,
        max_hours_per_week=20.0,
        min_monthly_take_home=1100.0,
        effective_tax_rate=0.15,
        dealbreakers=["cold calling", "overnight"],
    )


def test_compute_pay_projections_exact_math() -> None:
    proj_pass = compute_pay_projections(
        hourly_min=15.0,
        hourly_max=None,
        hours_min=20.0,
        hours_max=None,
        effective_tax_rate=0.15,
    )
    expected_net = round(15.0 * 20.0 * WEEKS_PER_MONTH * 0.85, 2)
    assert proj_pass["weekly_gross_min"] == 300.00
    assert proj_pass["weekly_gross_max"] == 300.00
    assert proj_pass["monthly_net_min"] == pytest.approx(expected_net)
    assert proj_pass["monthly_net_max"] == pytest.approx(expected_net)
    assert proj_pass["monthly_net_max"] >= 1100.0

    proj_fail = compute_pay_projections(
        hourly_min=15.0,
        hourly_max=15.0,
        hours_min=15.0,
        hours_max=15.0,
        effective_tax_rate=0.15,
    )
    assert proj_fail["weekly_gross_max"] == 225.00
    assert proj_fail["monthly_net_max"] == pytest.approx(round(225.0 * WEEKS_PER_MONTH * 0.85, 2))
    assert proj_fail["monthly_net_max"] < 1100.0


def test_monthly_net_floor_passes_and_fails() -> None:
    prefs = _base_prefs()

    passing_job = JobRecord(
        title="Library Assistant",
        hourly_min=15.0,
        hours_per_week_min=20.0,
        drive_minutes=20.0,
    )
    res_pass = evaluate_job_against_preferences(passing_job, prefs, [])
    assert res_pass.accepted is True
    assert res_pass.rejection_reasons == []
    assert res_pass.monthly_net_max is not None
    assert res_pass.monthly_net_max >= 1100.0

    low_hours_job = JobRecord(
        title="Library Assistant",
        hourly_min=15.0,
        hours_per_week_min=15.0,
        hours_per_week_max=15.0,
        drive_minutes=20.0,
    )
    res_fail = evaluate_job_against_preferences(low_hours_job, prefs, [])
    assert res_fail.accepted is False
    assert any("Monthly net" in reason for reason in res_fail.rejection_reasons)


def test_hourly_pay_and_full_time_rejections() -> None:
    prefs = _base_prefs()

    underpaid = JobRecord(
        title="Bookstore Clerk",
        hourly_min=14.0,
        hourly_max=14.0,
        hours_per_week_min=20.0,
        drive_minutes=20.0,
    )
    res_underpaid = evaluate_job_against_preferences(underpaid, prefs, [])
    assert res_underpaid.accepted is False
    assert any("$14.00 below $15.00" in r for r in res_underpaid.rejection_reasons)

    for emp_type in ("fulltime", "full-time", "Full Time"):
        ft_low = JobRecord(
            title="Office Coordinator",
            employment_type=emp_type,
            hourly_min=20.0,
            hourly_max=20.0,
            hours_per_week_min=40.0,
            drive_minutes=20.0,
        )
        res_ft_low = evaluate_job_against_preferences(ft_low, prefs, [])
        assert res_ft_low.accepted is False
        assert any("full-time" in r.lower() and "$21.00" in r for r in res_ft_low.rejection_reasons)

        ft_viable = JobRecord(
            title="Operations Specialist",
            employment_type=emp_type,
            hourly_min=21.0,
            hourly_max=35.0,
            drive_minutes=20.0,
        )
        res_ft_viable = evaluate_job_against_preferences(ft_viable, prefs, [])
        assert res_ft_viable.accepted is True
        assert res_ft_viable.monthly_net_min == pytest.approx(round(21.0 * 40.0 * WEEKS_PER_MONTH * 0.85, 2))

    pt_high = JobRecord(
        title="Specialist Consultant",
        employment_type="Part-time",
        hourly_min=100.0,
        hours_per_week_min=15.0,
        drive_minutes=20.0,
    )
    assert evaluate_job_against_preferences(pt_high, prefs, []).accepted is True

    unlabeled_ft_low = JobRecord(
        title="Warehouse Associate",
        hourly_min=18.0,
        hours_per_week_min=40.0,
        drive_minutes=20.0,
    )
    assert evaluate_job_against_preferences(unlabeled_ft_low, prefs, []).accepted is False

    unlabeled_ft_ok = JobRecord(
        title="Procurement Tech",
        hourly_min=24.0,
        hours_per_week_min=40.0,
        drive_minutes=20.0,
    )
    assert evaluate_job_against_preferences(unlabeled_ft_ok, prefs, []).accepted is True

    mixed_job = JobRecord(
        title="Archivist Aide",
        employment_type="Part-time or Full-time",
        hourly_min=20.0,
        hours_per_week_min=15.0,
        hours_per_week_max=20.0,
        drive_minutes=25.0,
    )
    res_mixed = evaluate_job_against_preferences(mixed_job, prefs, [])
    assert res_mixed.accepted is True


def test_missing_pay_and_missing_hours_are_flagged_not_rejected() -> None:
    prefs = _base_prefs()

    no_pay_job = JobRecord(
        title="Museum Greeter",
        hours_per_week_min=16.0,
        drive_minutes=22.0,
    )
    res_no_pay = evaluate_job_against_preferences(no_pay_job, prefs, [])
    assert res_no_pay.accepted is True
    assert res_no_pay.missing_pay is True
    assert res_no_pay.missing_hours is False
    assert res_no_pay.monthly_net_max is None

    no_hours_job = JobRecord(
        title="Lab Assistant",
        hourly_min=15.0,
        hourly_max=15.0,
        drive_minutes=25.0,
    )
    res_no_hours = evaluate_job_against_preferences(no_hours_job, prefs, [])
    assert res_no_hours.accepted is True
    assert res_no_hours.missing_pay is False
    assert res_no_hours.missing_hours is True
    assert res_no_hours.monthly_net_min == pytest.approx(
        round(15.0 * prefs.min_hours_per_week * WEEKS_PER_MONTH * 0.85, 2)
    )
    assert res_no_hours.monthly_net_max == pytest.approx(
        round(15.0 * prefs.max_hours_per_week * WEEKS_PER_MONTH * 0.85, 2)
    )


def test_dealbreaker_drive_time_and_avoid_zone_rejections() -> None:
    prefs = _base_prefs()
    zones = [
        AvoidZone(
            name="Old Campus",
            lat=43.6615,
            lng=-70.2750,
            radius_miles=2.0,
        )
    ]

    dealbreaker_job = JobRecord(
        title="Outbound Representative",
        description="Part-time shift doing cold calling and appointment setting.",
        hourly_min=20.0,
        hours_per_week_min=20.0,
        drive_minutes=25.0,
    )
    res_db = evaluate_job_against_preferences(dealbreaker_job, prefs, zones)
    assert res_db.accepted is False
    assert any("cold calling" in r.lower() for r in res_db.rejection_reasons)

    too_close = JobRecord(
        title="Corner Desk",
        hourly_min=20.0,
        hours_per_week_min=20.0,
        drive_minutes=10.0,
    )
    assert evaluate_job_against_preferences(too_close, prefs, zones).accepted is False

    too_far = JobRecord(
        title="Remote Town Clerk",
        hourly_min=20.0,
        hours_per_week_min=20.0,
        drive_minutes=65.0,
    )
    assert evaluate_job_against_preferences(too_far, prefs, zones).accepted is False

    inside_avoid = JobRecord(
        title="Campus Shop",
        hourly_min=20.0,
        hours_per_week_min=20.0,
        lat=43.6618,
        lng=-70.2752,
        drive_minutes=20.0,
    )
    res_zone = evaluate_job_against_preferences(inside_avoid, prefs, zones)
    assert res_zone.accepted is False
    assert res_zone.avoid_zone_hit == "Old Campus"
    assert any("Old Campus" in r for r in res_zone.rejection_reasons)


def test_credential_and_experience_gates_reject_unqualified_roles() -> None:
    from selkie.models import MasterProfile

    prefs = _base_prefs()
    profile = MasterProfile(
        summary="Procurement, aviation ground support, window installation, hospitality.",
        skills=["Vendor Sourcing", "Hand Tools"],
    )

    ct_job = JobRecord(
        title="Multi-Modality CT/X-Ray Technologist",
        employment_type="Full-time",
        hourly_min=38.0,
        drive_minutes=20.0,
    )
    res_ct = evaluate_job_against_preferences(ct_job, prefs, [], profile=profile)
    assert res_ct.accepted is False
    assert any("credential" in r.lower() for r in res_ct.rejection_reasons)

    deg_job = JobRecord(
        title="Operations Analyst",
        employment_type="Full-time",
        hourly_min=28.0,
        drive_minutes=20.0,
        description="Bachelor's degree required and minimum of 5 years of experience.",
    )
    assert evaluate_job_against_preferences(deg_job, prefs, [], profile=profile).accepted is False

    entry_job = JobRecord(
        title="Operations Coordinator",
        employment_type="Full-time",
        hourly_min=24.0,
        drive_minutes=20.0,
        description="Coordinate vendor quotes and shipping schedules.",
    )
    assert evaluate_job_against_preferences(entry_job, prefs, [], profile=profile).accepted is True


def test_dealbreakers_match_sales_and_doordash_in_title_or_company() -> None:
    prefs = _base_prefs()
    prefs.dealbreakers = ["sales", "doordash", "door dash", "dasher", "dashers"]

    for job in (
        JobRecord(title="Retail Sales Associate", hourly_min=18.0, hours_per_week_min=15.0, drive_minutes=20.0),
        JobRecord(title="Delivery Driver", company="DoorDash", hourly_min=18.0, hours_per_week_min=15.0, drive_minutes=20.0),
        JobRecord(title="Local Dashers Wanted", hourly_min=18.0, hours_per_week_min=15.0, drive_minutes=20.0),
    ):
        res = evaluate_job_against_preferences(job, prefs, [])
        assert res.accepted is False
        assert any("dealbreaker" in r.lower() for r in res.rejection_reasons)
