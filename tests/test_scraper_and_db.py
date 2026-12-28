"""Tests for new job/profile DB helpers and scraper normalization/ingestion."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from selkie.config import Settings
from selkie.db import (
    get_connection,
    get_job,
    init_db,
    list_jobs,
    list_recent_rejections,
    record_rejection,
    save_cached_geocode,
    update_job_status,
    upsert_job,
)
from selkie.models import (
    EducationItem,
    ExperienceItem,
    JobRecord,
    JobStatus,
    MasterProfile,
    ProjectItem,
    RejectionInput,
    UserPreferences,
)
from selkie.services.scraper import (
    normalize_hourly_pay,
    parse_hours_from_description,
    scrape_and_ingest,
)


def test_profile_stable_ids_and_job_status_values() -> None:
    assert JobStatus.DRAFTING == "drafting"
    assert JobStatus.READY_TO_SUBMIT == "ready_to_submit"

    profile = MasterProfile(
        experience=[
            ExperienceItem(company="Co A", title="Role A"),
            ExperienceItem(id="exp-9", company="Co B", title="Role B"),
            ExperienceItem(company="Co C", title="Role C"),
        ],
        projects=[ProjectItem(name="Proj A")],
        education=[EducationItem(institution="School A")],
    )
    assert [e.id for e in profile.experience] == ["exp-1", "exp-9", "exp-2"]
    assert profile.projects[0].id == "proj-1"
    assert profile.education[0].id == "edu-1"


def test_job_crud_list_filters_and_rejections(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        j1 = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:1",
                title="Verified Role",
                company="Good Co",
                hourly_min=18.0,
                hours_per_week_min=20.0,
                missing_pay=False,
                missing_hours=False,
                ai_fit_score=8.5,
            ),
        )
        j2 = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:2",
                title="Unverified Role",
                company="Mystery Co",
                missing_pay=True,
                missing_hours=False,
                ai_fit_score=7.0,
            ),
        )
        assert j1.id is not None and j2.id is not None

        assert len(list_jobs(conn, status=JobStatus.QUEUED)) == 2
        verified = list_jobs(conn, status=JobStatus.QUEUED, hide_unverified=True)
        assert [j.id for j in verified] == [j1.id]

        updated = update_job_status(conn, j1.id, JobStatus.APPLIED)
        assert updated is not None
        assert updated.status == JobStatus.APPLIED
        assert updated.applied_at is not None

        # Re-upserting by external_id preserves existing status
        re_upserted = upsert_job(
            conn,
            JobRecord(external_id="indeed:1", title="Verified Role Updated", status=JobStatus.QUEUED),
        )
        assert re_upserted.status == JobStatus.APPLIED
        assert re_upserted.title == "Verified Role Updated"

        record_rejection(conn, j2.id, RejectionInput(reason_tags=["missing_pay"], note="No pay info"))
        j2_after = get_job(conn, j2.id)
        assert j2_after is not None and j2_after.status == JobStatus.REJECTED

        recent = list_recent_rejections(conn, limit=15)
        assert len(recent) == 1
        assert recent[0].job_title == "Unverified Role"
        assert recent[0].reason_tags == ["missing_pay"]
    finally:
        conn.close()


def test_scraper_normalization_and_ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    assert normalize_hourly_pay(41600, 45760, "yearly") == (20.0, 22.0)
    assert normalize_hourly_pay(800, None, "weekly") == (20.0, None)
    assert parse_hours_from_description("Flexible schedule, 15-20 hours per week.") == (15.0, 20.0)
    assert parse_hours_from_description("Works 18 hrs/week in mornings.") == (18.0, 18.0)

    conn = get_connection(db_path)
    try:
        save_cached_geocode(conn, "Brunswick, ME", 43.9145, -69.9653, "Brunswick, ME")

        df = pd.DataFrame(
            [
                {
                    "id": "job-good",
                    "site": "indeed",
                    "job_url": "https://example.com/1",
                    "title": "Archive Clerk",
                    "company": "Bowdoin Archive",
                    "company_url": "https://www.bowdoin.edu",
                    "location": "Brunswick, ME",
                    "job_type": "parttime",
                    "interval": "hourly",
                    "min_amount": 18.0,
                    "max_amount": 20.0,
                    "description": "Quiet 16-20 hours per week cataloging collection.",
                },
                {
                    "id": "job-good",
                    "site": "indeed",
                    "job_url": "https://example.com/1",
                    "title": "Archive Clerk",
                    "company": "Bowdoin Archive",
                    "company_url": "https://www.bowdoin.edu",
                    "location": "Brunswick, ME",
                    "job_type": "parttime",
                    "interval": "hourly",
                    "min_amount": 18.0,
                    "max_amount": 20.0,
                    "description": "Quiet 16-20 hours per week cataloging collection.",
                },
                {
                    "id": "job-lowpay",
                    "site": "indeed",
                    "job_url": "https://example.com/2",
                    "title": "Low Pay Clerk",
                    "company": "Cheap Co",
                    "company_url": None,
                    "location": "Brunswick, ME",
                    "job_type": "parttime",
                    "interval": "hourly",
                    "min_amount": 12.0,
                    "max_amount": 12.0,
                    "description": "15 hours per week",
                },
            ]
        )

        monkeypatch.setattr("jobspy.scrape_jobs", lambda **kwargs: df)
        monkeypatch.setattr(
            "selkie.services.scraper.compute_drive_minutes",
            lambda *args, **kwargs: 32.0,
        )

        prefs = UserPreferences(
            home_address="Portland, ME",
            home_lat=43.6591,
            home_lng=-70.2568,
            min_drive_minutes=15,
            max_drive_minutes=60,
            search_terms=["archive"],
        )
        summary = scrape_and_ingest(
            conn,
            prefs,
            avoid_zones=[],
            settings=Settings(_env_file=None),
            results_wanted=10,
            sites=["indeed"],
        )

        assert summary == {"scraped": 3, "accepted": 1, "filtered_out": 1, "duplicates": 1}
        stored = list_jobs(conn)
        assert len(stored) == 1
        assert stored[0].title == "Archive Clerk"
        assert stored[0].company_domain == "bowdoin.edu"
        assert stored[0].monthly_net_max is not None
    finally:
        conn.close()


def test_resolve_board_location_and_per_site_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from selkie.services.scraper import _DEFAULT_SITES, _resolve_board_location

    assert _DEFAULT_SITES == ["indeed", "glassdoor"]

    db_path = tmp_path / "selkie.db"
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        save_cached_geocode(
            conn,
            "100 e example st",
            33.0001,
            -111.0001,
            "100, East Example Street, Sample Manor, Exampleville, Sample County, Arizona, 00000, United States",
        )
        assert (
            _resolve_board_location(conn, UserPreferences(home_address="100 e example st"))
            == "Exampleville, Arizona"
        )
        assert (
            _resolve_board_location(
                conn, UserPreferences(home_address="100 E Example St, Exampleville, AZ")
            )
            == "Exampleville, AZ"
        )
        assert (
            _resolve_board_location(conn, UserPreferences(home_address="Exampleville, AZ"))
            == "Exampleville, AZ"
        )

        save_cached_geocode(conn, "Exampleville, AZ", 33.0002, -111.0002, "Exampleville, AZ")
        seen_locations: list[str | None] = []

        def fake_scrape(**kwargs):
            seen_locations.append(kwargs.get("location"))
            site = kwargs["site_name"][0]
            if site == "glassdoor":
                raise RuntimeError("temporary glassdoor error")
            return pd.DataFrame(
                [
                    {
                        "id": "ind-1",
                        "site": "indeed",
                        "job_url": "https://example.com/ind-1",
                        "title": "Ops Coordinator",
                        "company": "Desert Aero",
                        "location": "Exampleville, AZ",
                        "job_type": "fulltime",
                        "interval": "hourly",
                        "min_amount": 25.0,
                        "max_amount": 28.0,
                        "description": "40 hours per week.",
                    }
                ]
            )

        monkeypatch.setattr("jobspy.scrape_jobs", fake_scrape)
        monkeypatch.setattr(
            "selkie.services.scraper.compute_drive_minutes", lambda *args, **kwargs: 20.0
        )

        prefs = UserPreferences(
            home_address="100 e example st",
            home_lat=33.0001,
            home_lng=-111.0001,
            search_terms=["operations"],
        )
        summary = scrape_and_ingest(
            conn, prefs, avoid_zones=[], settings=Settings(_env_file=None), results_wanted=5
        )
        assert summary["accepted"] == 1
        assert seen_locations == ["Exampleville, Arizona", "Exampleville, Arizona"]
    finally:
        conn.close()
