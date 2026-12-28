"""Tests for SQLite schema initialization, constraints, and repository CRUD."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from selkie.config import Settings
from selkie.db import (
    add_avoid_zone,
    delete_avoid_zone,
    get_connection,
    get_master_profile,
    get_user_preferences,
    init_db,
    list_avoid_zones,
    update_master_profile,
    update_user_preferences,
)
from selkie.models import (
    AvoidZone,
    EducationItem,
    ExperienceItem,
    MasterProfile,
    ProjectItem,
    ScoreWeights,
    UserPreferences,
)

EXPECTED_TABLES = {
    "user_preferences",
    "avoid_zones",
    "master_profile",
    "jobs",
    "rejections",
    "resume_drafts",
    "gmail_threads",
    "job_scores",
    "interview_prep",
    "geocode_cache",
}


def test_wal_and_foreign_keys_active(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert foreign_keys == 1

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO rejections (job_id, reason_tags_json, note, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (999999, "[]", "orphan", "2026-01-01T00:00:00Z"),
            )
    finally:
        conn.close()


def test_init_db_idempotent_and_seeds_defaults(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert EXPECTED_TABLES.issubset(tables)

        prefs = get_user_preferences(conn)
        assert prefs.id == 1
        assert prefs.min_drive_minutes == 0
        assert prefs.max_drive_minutes == 60
        assert prefs.min_hourly_pay == 15.0
        assert prefs.min_hours_per_week == 10.0
        assert prefs.max_hours_per_week == 20.0
        assert prefs.min_monthly_take_home == 1100.0
        assert prefs.effective_tax_rate == 0.15
        assert prefs.dealbreakers == []
        assert prefs.search_terms == []
        assert prefs.score_weights == ScoreWeights(
            take_home_pay=0.2,
            enjoyability=0.2,
            travel_distance=0.2,
            privacy_odds=0.2,
            networking=0.2,
        )

        profile = get_master_profile(conn)
        assert profile.id == 1
        assert profile.experience == []
        assert profile.skills == []
        assert profile.projects == []
        assert profile.education == []

        prefs.home_address = "123 Harbor Way"
        update_user_preferences(conn, prefs)
    finally:
        conn.close()

    init_db(db_path)

    conn = get_connection(db_path)
    try:
        prefs_after = get_user_preferences(conn)
        assert prefs_after.home_address == "123 Harbor Way"
    finally:
        conn.close()


def test_preferences_avoid_zones_and_master_profile_round_trip(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        updated_prefs = update_user_preferences(
            conn,
            UserPreferences(
                home_address="400 Main St, Portland, ME",
                home_lat=43.6591,
                home_lng=-70.2568,
                min_drive_minutes=10,
                max_drive_minutes=45,
                min_hourly_pay=18.5,
                min_hours_per_week=12.0,
                max_hours_per_week=24.0,
                min_monthly_take_home=1400.0,
                effective_tax_rate=0.18,
                dealbreakers=["overnight", "cold calling"],
                search_terms=["library assistant", "museum desk"],
                score_weights=ScoreWeights(
                    take_home_pay=0.3,
                    enjoyability=0.25,
                    travel_distance=0.2,
                    privacy_odds=0.15,
                    networking=0.1,
                ),
            ),
        )
        assert updated_prefs.home_address == "400 Main St, Portland, ME"
        assert updated_prefs.home_lat == pytest.approx(43.6591)
        assert updated_prefs.dealbreakers == ["overnight", "cold calling"]
        assert updated_prefs.search_terms == ["library assistant", "museum desk"]
        assert updated_prefs.score_weights.take_home_pay == pytest.approx(0.3)

        zone_a = add_avoid_zone(
            conn,
            AvoidZone(
                name="Old Campus",
                address="99 College Ave",
                lat=43.6615,
                lng=-70.2750,
                radius_miles=2.5,
                radius_minutes=6,
            ),
        )
        zone_b = add_avoid_zone(
            conn,
            AvoidZone(
                name="Mall District",
                address="1000 Mall Rd",
                lat=43.6360,
                lng=-70.3340,
            ),
        )
        assert zone_a.id is not None
        assert zone_b.id is not None

        zones = list_avoid_zones(conn)
        assert [z.name for z in zones] == ["Old Campus", "Mall District"]
        assert zones[0].radius_miles == pytest.approx(2.5)
        assert zones[1].radius_minutes == 8

        assert delete_avoid_zone(conn, zone_a.id) is True
        assert delete_avoid_zone(conn, zone_a.id) is False
        assert [z.name for z in list_avoid_zones(conn)] == ["Mall District"]

        saved_profile = update_master_profile(
            conn,
            MasterProfile(
                full_name="Jordan Avery",
                email="jordan@example.com",
                phone="555-0142",
                location="Portland, ME",
                summary="Calm front-desk and technical support specialist.",
                experience=[
                    ExperienceItem(
                        company="Harbor Books",
                        title="Desk Associate",
                        location="Portland, ME",
                        start_date="2023-05",
                        end_date="2025-08",
                        highlights=[
                            "Managed POS and catalog inventory",
                            "Assisted 60+ visitors per shift",
                        ],
                    )
                ],
                skills=["Cataloging", "Python", "Customer Service"],
                projects=[
                    ProjectItem(
                        name="Local Archive Index",
                        url="https://example.org/archive",
                        summary="Searchable catalog tool",
                        highlights=["Indexed 1,200 pamphlets", "Reduced lookup time by 40%"],
                    )
                ],
                education=[
                    EducationItem(
                        institution="Southern Maine Community College",
                        area="Information Technology",
                        degree="Certificate",
                        start_date="2022-09",
                        end_date="2024-05",
                        highlights=["Dean's list"],
                    )
                ],
                availability_notes="Weekdays 9am-3pm",
                honesty_rules="Never invent dates, titles, or metrics.",
            ),
        )

        fetched_profile = get_master_profile(conn)
        assert fetched_profile == saved_profile
        assert fetched_profile.experience[0].highlights == [
            "Managed POS and catalog inventory",
            "Assisted 60+ visitors per shift",
        ]
        assert fetched_profile.projects[0].highlights[1] == "Reduced lookup time by 40%"
        assert fetched_profile.education[0].institution == "Southern Maine Community College"
        assert fetched_profile.skills == ["Cataloging", "Python", "Customer Service"]
    finally:
        conn.close()


def test_job_scores_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO jobs (external_id, source_board, title, company, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("ext-1", "indeed", "Archivist Aide", "City Library", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
        job_id = cursor.lastrowid

        with conn:
            conn.execute(
                """
                INSERT INTO job_scores (
                    job_id, phase, take_home_pay, enjoyability, travel_distance,
                    privacy_odds, networking, weighted_total, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_id, "pre", 7.0, 8.0, 9.0, 8.0, 6.0, 7.6, "initial", "2026-01-01T00:00:00Z"),
            )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO job_scores (
                        job_id, phase, take_home_pay, enjoyability, travel_distance,
                        privacy_odds, networking, weighted_total, notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, "pre", 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, "dup", "2026-01-01T00:00:00Z"),
                )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO job_scores (
                        job_id, phase, take_home_pay, enjoyability, travel_distance,
                        privacy_odds, networking, weighted_total, notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, "mid", 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, "bad phase", "2026-01-01T00:00:00Z"),
                )

        with conn:
            conn.execute(
                """
                INSERT INTO job_scores (
                    job_id, phase, take_home_pay, enjoyability, travel_distance,
                    privacy_odds, networking, weighted_total, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_id, "post", 8.0, 9.0, 9.0, 8.5, 7.0, 8.3, "after interview", "2026-01-02T00:00:00Z"),
            )

        rows = conn.execute(
            "SELECT phase FROM job_scores WHERE job_id = ? ORDER BY phase ASC",
            (job_id,),
        ).fetchall()
        assert [row["phase"] for row in rows] == ["post", "pre"]
    finally:
        conn.close()


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.db_path == Path("data/selkie.db")
    assert settings.data_dir == Path("data")
    assert settings.llm_provider == "none"
    assert settings.cli_timeout_seconds == 120
    assert settings.gmail_credentials_path == Path("data/gmail_credentials.json")
    assert settings.gmail_token_path == Path("data/gmail_token.json")
