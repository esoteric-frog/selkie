"""SQLite schema initialization and repository helpers."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from selkie.models import (
    AvoidZone,
    EducationItem,
    ExperienceItem,
    JobRecord,
    JobScoreInput,
    JobStatus,
    MasterProfile,
    ProjectItem,
    RejectionInput,
    RejectionRecord,
    ScoreWeights,
    UserPreferences,
    populate_profile_item_ids,
    url_key,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS user_preferences (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    home_address TEXT NOT NULL DEFAULT '',
    home_lat REAL,
    home_lng REAL,
    min_drive_minutes INTEGER NOT NULL DEFAULT 0,
    max_drive_minutes INTEGER NOT NULL DEFAULT 60,
    min_hourly_pay REAL NOT NULL DEFAULT 15.0,
    full_time_min_hourly_pay REAL NOT NULL DEFAULT 21.0,
    min_hours_per_week REAL NOT NULL DEFAULT 10.0,
    max_hours_per_week REAL NOT NULL DEFAULT 20.0,
    min_monthly_take_home REAL NOT NULL DEFAULT 1100.0,
    effective_tax_rate REAL NOT NULL DEFAULT 0.15,
    dealbreakers_json TEXT NOT NULL DEFAULT '[]',
    search_terms_json TEXT NOT NULL DEFAULT '[]',
    score_weights_json TEXT NOT NULL DEFAULT '{"take_home_pay": 0.2, "enjoyability": 0.2, "travel_distance": 0.2, "privacy_odds": 0.2, "networking": 0.2}',
    rank_pay_weight REAL NOT NULL DEFAULT 0.45,
    rank_enjoy_weight REAL NOT NULL DEFAULT 0.35,
    rank_commute_weight REAL NOT NULL DEFAULT 0.20,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS avoid_zones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    radius_miles REAL NOT NULL DEFAULT 3.0,
    radius_minutes INTEGER NOT NULL DEFAULT 8,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS master_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    full_name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    experience_json TEXT NOT NULL DEFAULT '[]',
    skills_json TEXT NOT NULL DEFAULT '[]',
    projects_json TEXT NOT NULL DEFAULT '[]',
    education_json TEXT NOT NULL DEFAULT '[]',
    availability_notes TEXT NOT NULL DEFAULT '',
    honesty_rules TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deleted_jobs (
    external_id TEXT,
    url TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT UNIQUE,
    source_board TEXT,
    title TEXT NOT NULL,
    company TEXT,
    company_domain TEXT,
    url TEXT,
    location_raw TEXT,
    lat REAL,
    lng REAL,
    approx_location INTEGER NOT NULL DEFAULT 0,
    employment_type TEXT,
    hourly_min REAL,
    hourly_max REAL,
    hours_per_week_min REAL,
    hours_per_week_max REAL,
    missing_pay INTEGER NOT NULL DEFAULT 0,
    missing_hours INTEGER NOT NULL DEFAULT 0,
    weekly_gross_min REAL,
    weekly_gross_max REAL,
    monthly_net_min REAL,
    monthly_net_max REAL,
    drive_minutes REAL,
    avoid_zone_hit TEXT,
    description TEXT,
    ai_day_to_day TEXT,
    ai_privacy_note TEXT,
    ai_networking_note TEXT,
    ai_requirements TEXT,
    ai_people_score INTEGER,
    user_enjoyability REAL,
    ai_fit_score REAL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    reason_tags_json TEXT NOT NULL DEFAULT '[]',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resume_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    rendercv_yaml TEXT,
    source_trace_json TEXT NOT NULL DEFAULT '[]',
    answers_json TEXT NOT NULL DEFAULT '[]',
    pdf_path TEXT,
    preview_png_path TEXT,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    hand_edited INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gmail_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    gmail_thread_id TEXT UNIQUE,
    gmail_message_id TEXT,
    sender TEXT,
    subject TEXT,
    snippet TEXT,
    received_at TEXT,
    classification TEXT,
    unread INTEGER NOT NULL DEFAULT 1,
    draft_id TEXT,
    created_at TEXT NOT NULL,
    suggestion_closed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS job_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    phase TEXT NOT NULL CHECK(phase IN ('pre', 'post')),
    take_home_pay REAL,
    enjoyability REAL,
    travel_distance REAL,
    privacy_odds REAL,
    networking REAL,
    weighted_total REAL,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, phase)
);

CREATE TABLE IF NOT EXISTS interview_prep (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    core_questions_json TEXT NOT NULL DEFAULT '[]',
    role_questions_json TEXT NOT NULL DEFAULT '[]',
    user_notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS geocode_cache (
    query TEXT PRIMARY KEY,
    lat REAL,
    lng REAL,
    display_name TEXT,
    created_at TEXT NOT NULL
);
"""


def _utc_now() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(UTC).isoformat()


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode, foreign keys, and Row factory."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.row_factory = sqlite3.Row
    conn.create_function("casefold", 1, lambda text: (text or "").casefold(), deterministic=True)
    conn.create_function("url_key", 1, url_key, deterministic=True)
    return conn


def init_db(db_path: Path) -> None:
    """Create all schema tables idempotently and seed default singleton rows."""
    conn = get_connection(db_path)
    try:
        conn.executescript(_SCHEMA_SQL)
        pref_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(user_preferences)").fetchall()
        }
        if "full_time_min_hourly_pay" not in pref_cols:
            with conn:
                conn.execute(
                    "ALTER TABLE user_preferences ADD COLUMN full_time_min_hourly_pay REAL NOT NULL DEFAULT 21.0"
                )
        if "rank_pay_weight" not in pref_cols:
            with conn:
                conn.execute(
                    "ALTER TABLE user_preferences ADD COLUMN rank_pay_weight REAL NOT NULL DEFAULT 0.45"
                )
        if "rank_enjoy_weight" not in pref_cols:
            with conn:
                conn.execute(
                    "ALTER TABLE user_preferences ADD COLUMN rank_enjoy_weight REAL NOT NULL DEFAULT 0.35"
                )
        if "rank_commute_weight" not in pref_cols:
            with conn:
                conn.execute(
                    "ALTER TABLE user_preferences ADD COLUMN rank_commute_weight REAL NOT NULL DEFAULT 0.20"
                )
        if "title_dealbreakers_json" not in pref_cols:
            with conn:
                conn.execute(
                    "ALTER TABLE user_preferences ADD COLUMN title_dealbreakers_json TEXT NOT NULL DEFAULT '[]'"
                )

        job_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "ai_requirements" not in job_cols:
            with conn:
                conn.execute("ALTER TABLE jobs ADD COLUMN ai_requirements TEXT")
        if "ai_people_score" not in job_cols:
            with conn:
                conn.execute("ALTER TABLE jobs ADD COLUMN ai_people_score INTEGER")
        if "user_enjoyability" not in job_cols:
            with conn:
                conn.execute("ALTER TABLE jobs ADD COLUMN user_enjoyability REAL")
        draft_cols = {row["name"] for row in conn.execute("PRAGMA table_info(resume_drafts)").fetchall()}
        if "hand_edited" not in draft_cols:
            with conn:
                conn.execute("ALTER TABLE resume_drafts ADD COLUMN hand_edited INTEGER NOT NULL DEFAULT 0")
        thread_cols = {row["name"] for row in conn.execute("PRAGMA table_info(gmail_threads)").fetchall()}
        if "suggestion_closed" not in thread_cols:
            with conn:
                conn.execute("ALTER TABLE gmail_threads ADD COLUMN suggestion_closed INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE gmail_threads SET suggestion_closed = 1")
        now = _utc_now()
        default_prefs = UserPreferences()
        default_profile = MasterProfile()

        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO user_preferences (
                    id, home_address, home_lat, home_lng,
                    min_drive_minutes, max_drive_minutes,
                    min_hourly_pay, full_time_min_hourly_pay, min_hours_per_week, max_hours_per_week,
                    min_monthly_take_home, effective_tax_rate,
                    dealbreakers_json, search_terms_json, score_weights_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    default_prefs.home_address,
                    default_prefs.home_lat,
                    default_prefs.home_lng,
                    default_prefs.min_drive_minutes,
                    default_prefs.max_drive_minutes,
                    default_prefs.min_hourly_pay,
                    default_prefs.full_time_min_hourly_pay,
                    default_prefs.min_hours_per_week,
                    default_prefs.max_hours_per_week,
                    default_prefs.min_monthly_take_home,
                    default_prefs.effective_tax_rate,
                    json.dumps(default_prefs.dealbreakers),
                    json.dumps(default_prefs.search_terms),
                    default_prefs.score_weights.model_dump_json(),
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO master_profile (
                    id, full_name, email, phone, location, summary,
                    experience_json, skills_json, projects_json, education_json,
                    availability_notes, honesty_rules, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    default_profile.full_name,
                    default_profile.email,
                    default_profile.phone,
                    default_profile.location,
                    default_profile.summary,
                    "[]",
                    "[]",
                    "[]",
                    "[]",
                    default_profile.availability_notes,
                    default_profile.honesty_rules,
                    now,
                ),
            )
    finally:
        conn.close()


def _row_to_preferences(row: sqlite3.Row) -> UserPreferences:
    """Convert a user_preferences database row into a UserPreferences model."""
    return UserPreferences(
        id=row["id"],
        home_address=row["home_address"],
        home_lat=row["home_lat"],
        home_lng=row["home_lng"],
        min_drive_minutes=row["min_drive_minutes"],
        max_drive_minutes=row["max_drive_minutes"],
        min_hourly_pay=row["min_hourly_pay"],
        full_time_min_hourly_pay=row["full_time_min_hourly_pay"],
        min_hours_per_week=row["min_hours_per_week"],
        max_hours_per_week=row["max_hours_per_week"],
        min_monthly_take_home=row["min_monthly_take_home"],
        effective_tax_rate=row["effective_tax_rate"],
        dealbreakers=json.loads(row["dealbreakers_json"]),
        title_dealbreakers=json.loads(row["title_dealbreakers_json"]),
        search_terms=json.loads(row["search_terms_json"]),
        score_weights=ScoreWeights.model_validate_json(row["score_weights_json"]),
        rank_pay_weight=float(row["rank_pay_weight"]),
        rank_enjoy_weight=float(row["rank_enjoy_weight"]),
        rank_commute_weight=float(row["rank_commute_weight"]),
        updated_at=row["updated_at"],
    )


def get_user_preferences(conn: sqlite3.Connection) -> UserPreferences:
    """Fetch the singleton user preferences row."""
    row = conn.execute("SELECT * FROM user_preferences WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("user_preferences singleton row is missing; call init_db first")
    return _row_to_preferences(row)


def update_user_preferences(conn: sqlite3.Connection, prefs: UserPreferences) -> UserPreferences:
    """Persist updates to the singleton user preferences row and return the saved model."""
    now = _utc_now()
    old = get_user_preferences(conn)
    old_point, new_point = (old.home_lat, old.home_lng), (prefs.home_lat, prefs.home_lng)
    if None in old_point or None in new_point:
        moved = old.home_address != prefs.home_address
    else:
        moved = old_point != new_point
    with conn:
        if moved:
            conn.execute("UPDATE jobs SET drive_minutes = NULL")
        conn.execute(
            """
            UPDATE user_preferences
            SET home_address = ?,
                home_lat = ?,
                home_lng = ?,
                min_drive_minutes = ?,
                max_drive_minutes = ?,
                min_hourly_pay = ?,
                full_time_min_hourly_pay = ?,
                min_hours_per_week = ?,
                max_hours_per_week = ?,
                min_monthly_take_home = ?,
                effective_tax_rate = ?,
                dealbreakers_json = ?,
                title_dealbreakers_json = ?,
                search_terms_json = ?,
                score_weights_json = ?,
                rank_pay_weight = ?,
                rank_enjoy_weight = ?,
                rank_commute_weight = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (
                prefs.home_address,
                prefs.home_lat,
                prefs.home_lng,
                prefs.min_drive_minutes,
                prefs.max_drive_minutes,
                prefs.min_hourly_pay,
                prefs.full_time_min_hourly_pay,
                prefs.min_hours_per_week,
                prefs.max_hours_per_week,
                prefs.min_monthly_take_home,
                prefs.effective_tax_rate,
                json.dumps(prefs.dealbreakers),
                json.dumps(prefs.title_dealbreakers),
                json.dumps(prefs.search_terms),
                prefs.score_weights.model_dump_json(),
                prefs.rank_pay_weight,
                prefs.rank_enjoy_weight,
                prefs.rank_commute_weight,
                now,
            ),
        )
    return get_user_preferences(conn)


def _row_to_avoid_zone(row: sqlite3.Row) -> AvoidZone:
    """Convert an avoid_zones database row into an AvoidZone model."""
    return AvoidZone(
        id=row["id"],
        name=row["name"],
        address=row["address"],
        lat=row["lat"],
        lng=row["lng"],
        radius_miles=row["radius_miles"],
        radius_minutes=row["radius_minutes"],
        created_at=row["created_at"],
    )


def list_avoid_zones(conn: sqlite3.Connection) -> list[AvoidZone]:
    """Return all configured avoid zones ordered by id."""
    rows = conn.execute("SELECT * FROM avoid_zones ORDER BY id ASC").fetchall()
    return [_row_to_avoid_zone(row) for row in rows]


def add_avoid_zone(conn: sqlite3.Connection, zone: AvoidZone) -> AvoidZone:
    """Insert a new avoid zone and return the persisted record with its id."""
    now = _utc_now()
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO avoid_zones (name, address, lat, lng, radius_miles, radius_minutes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                zone.name,
                zone.address,
                zone.lat,
                zone.lng,
                zone.radius_miles,
                zone.radius_minutes,
                now,
            ),
        )
    zone_id = cursor.lastrowid
    row = conn.execute("SELECT * FROM avoid_zones WHERE id = ?", (zone_id,)).fetchone()
    if row is None:
        raise RuntimeError("Failed to read inserted avoid_zone")
    return _row_to_avoid_zone(row)


def delete_avoid_zone(conn: sqlite3.Connection, zone_id: int) -> bool:
    """Delete an avoid zone by id; returns True if a row was removed."""
    with conn:
        cursor = conn.execute("DELETE FROM avoid_zones WHERE id = ?", (zone_id,))
    return cursor.rowcount > 0


def _row_to_master_profile(row: sqlite3.Row) -> MasterProfile:
    """Convert a master_profile database row into a MasterProfile model."""
    return MasterProfile(
        id=row["id"],
        full_name=row["full_name"],
        email=row["email"],
        phone=row["phone"],
        location=row["location"],
        summary=row["summary"],
        experience=[ExperienceItem.model_validate(item) for item in json.loads(row["experience_json"])],
        skills=json.loads(row["skills_json"]),
        projects=[ProjectItem.model_validate(item) for item in json.loads(row["projects_json"])],
        education=[EducationItem.model_validate(item) for item in json.loads(row["education_json"])],
        availability_notes=row["availability_notes"],
        honesty_rules=row["honesty_rules"],
        updated_at=row["updated_at"],
    )


def get_master_profile(conn: sqlite3.Connection) -> MasterProfile:
    """Fetch the singleton master profile row."""
    row = conn.execute("SELECT * FROM master_profile WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("master_profile singleton row is missing; call init_db first")
    return _row_to_master_profile(row)


def update_master_profile(conn: sqlite3.Connection, profile: MasterProfile) -> MasterProfile:
    """Persist updates to the singleton master profile row and return the saved model."""
    populate_profile_item_ids(profile)
    now = _utc_now()
    with conn:
        conn.execute(
            """
            UPDATE master_profile
            SET full_name = ?,
                email = ?,
                phone = ?,
                location = ?,
                summary = ?,
                experience_json = ?,
                skills_json = ?,
                projects_json = ?,
                education_json = ?,
                availability_notes = ?,
                honesty_rules = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (
                profile.full_name,
                profile.email,
                profile.phone,
                profile.location,
                profile.summary,
                json.dumps([item.model_dump() for item in profile.experience]),
                json.dumps(profile.skills),
                json.dumps([item.model_dump() for item in profile.projects]),
                json.dumps([item.model_dump() for item in profile.education]),
                profile.availability_notes,
                profile.honesty_rules,
                now,
            ),
        )
    return get_master_profile(conn)


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    """Convert a jobs database row into a JobRecord model."""
    return JobRecord(
        id=row["id"],
        external_id=row["external_id"],
        source_board=row["source_board"],
        title=row["title"],
        company=row["company"],
        company_domain=row["company_domain"],
        url=row["url"],
        location_raw=row["location_raw"],
        lat=row["lat"],
        lng=row["lng"],
        approx_location=bool(row["approx_location"]),
        employment_type=row["employment_type"],
        hourly_min=row["hourly_min"],
        hourly_max=row["hourly_max"],
        hours_per_week_min=row["hours_per_week_min"],
        hours_per_week_max=row["hours_per_week_max"],
        missing_pay=bool(row["missing_pay"]),
        missing_hours=bool(row["missing_hours"]),
        weekly_gross_min=row["weekly_gross_min"],
        weekly_gross_max=row["weekly_gross_max"],
        monthly_net_min=row["monthly_net_min"],
        monthly_net_max=row["monthly_net_max"],
        drive_minutes=row["drive_minutes"],
        avoid_zone_hit=row["avoid_zone_hit"],
        description=row["description"],
        ai_day_to_day=row["ai_day_to_day"],
        ai_privacy_note=row["ai_privacy_note"],
        ai_networking_note=row["ai_networking_note"],
        ai_requirements=row["ai_requirements"],
        ai_people_score=row["ai_people_score"],
        user_enjoyability=row["user_enjoyability"],
        ai_fit_score=row["ai_fit_score"],
        status=JobStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        applied_at=row["applied_at"],
    )


def get_job(conn: sqlite3.Connection, job_id: int) -> JobRecord | None:
    """Fetch a job posting by primary key."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_job(row) if row is not None else None


def get_job_by_external_id(conn: sqlite3.Connection, external_id: str) -> JobRecord | None:
    """Fetch a job posting by its external board identifier."""
    row = conn.execute("SELECT * FROM jobs WHERE external_id = ?", (external_id,)).fetchone()
    return _row_to_job(row) if row is not None else None


def delete_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Delete a job and remember it so a later scan does not bring it back."""
    with conn:
        conn.execute(
            "INSERT INTO deleted_jobs (external_id, url) SELECT external_id, url FROM jobs WHERE id = ?",
            (job_id,),
        )
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def is_known_posting(conn: sqlite3.Connection, external_id: str, url: str | None) -> bool:
    """Return True if this posting is already saved or was deleted by the user."""
    row = conn.execute(
        """
        SELECT 1 FROM jobs WHERE external_id = ? OR url_key(url) = url_key(?)
        UNION ALL
        SELECT 1 FROM deleted_jobs WHERE external_id = ? OR url_key(url) = url_key(?)
        """,
        (external_id, url, external_id, url),
    ).fetchone()
    return row is not None


def upsert_job(conn: sqlite3.Connection, job: JobRecord) -> JobRecord:
    """Insert a new job or update an existing job matched by id or external_id."""
    now = _utc_now()
    existing: sqlite3.Row | None = None
    if job.id is not None:
        existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone()
    elif job.external_id is not None:
        existing = conn.execute(
            "SELECT * FROM jobs WHERE external_id = ?", (job.external_id,)
        ).fetchone()

    if existing is None:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO jobs (
                    external_id, source_board, title, company, company_domain, url,
                    location_raw, lat, lng, approx_location, employment_type,
                    hourly_min, hourly_max, hours_per_week_min, hours_per_week_max,
                    missing_pay, missing_hours, weekly_gross_min, weekly_gross_max,
                    monthly_net_min, monthly_net_max, drive_minutes, avoid_zone_hit,
                    description, ai_day_to_day, ai_privacy_note, ai_networking_note,
                    ai_fit_score, status, created_at, updated_at, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.external_id,
                    job.source_board,
                    job.title,
                    job.company,
                    job.company_domain,
                    job.url,
                    job.location_raw,
                    job.lat,
                    job.lng,
                    int(job.approx_location),
                    job.employment_type,
                    job.hourly_min,
                    job.hourly_max,
                    job.hours_per_week_min,
                    job.hours_per_week_max,
                    int(job.missing_pay),
                    int(job.missing_hours),
                    job.weekly_gross_min,
                    job.weekly_gross_max,
                    job.monthly_net_min,
                    job.monthly_net_max,
                    job.drive_minutes,
                    job.avoid_zone_hit,
                    job.description,
                    job.ai_day_to_day,
                    job.ai_privacy_note,
                    job.ai_networking_note,
                    job.ai_fit_score,
                    str(job.status),
                    job.created_at or now,
                    now,
                    job.applied_at,
                ),
            )
        target_id = cursor.lastrowid
        if target_id is None:
            raise RuntimeError("Failed to insert job record")
        result = get_job(conn, target_id)
        if result is None:
            raise RuntimeError("Failed to read inserted job record")
        return result

    target_id = int(existing["id"])
    preserve_status = job.id is None
    next_status = existing["status"] if preserve_status else str(job.status)
    next_applied_at = existing["applied_at"] if preserve_status else job.applied_at
    next_day_to_day = job.ai_day_to_day if job.ai_day_to_day is not None else existing["ai_day_to_day"]
    next_privacy = job.ai_privacy_note if job.ai_privacy_note is not None else existing["ai_privacy_note"]
    next_networking = (
        job.ai_networking_note if job.ai_networking_note is not None else existing["ai_networking_note"]
    )
    next_fit = job.ai_fit_score if job.ai_fit_score is not None else existing["ai_fit_score"]

    with conn:
        conn.execute(
            """
            UPDATE jobs
            SET external_id = COALESCE(?, external_id),
                source_board = ?,
                title = ?,
                company = ?,
                company_domain = ?,
                url = ?,
                location_raw = ?,
                lat = ?,
                lng = ?,
                approx_location = ?,
                employment_type = ?,
                hourly_min = ?,
                hourly_max = ?,
                hours_per_week_min = ?,
                hours_per_week_max = ?,
                missing_pay = ?,
                missing_hours = ?,
                weekly_gross_min = ?,
                weekly_gross_max = ?,
                monthly_net_min = ?,
                monthly_net_max = ?,
                drive_minutes = ?,
                avoid_zone_hit = ?,
                description = ?,
                ai_day_to_day = ?,
                ai_privacy_note = ?,
                ai_networking_note = ?,
                ai_fit_score = ?,
                status = ?,
                updated_at = ?,
                applied_at = ?
            WHERE id = ?
            """,
            (
                job.external_id,
                job.source_board,
                job.title,
                job.company,
                job.company_domain,
                job.url,
                job.location_raw,
                job.lat,
                job.lng,
                int(job.approx_location),
                job.employment_type,
                job.hourly_min,
                job.hourly_max,
                job.hours_per_week_min,
                job.hours_per_week_max,
                int(job.missing_pay),
                int(job.missing_hours),
                job.weekly_gross_min,
                job.weekly_gross_max,
                job.monthly_net_min,
                job.monthly_net_max,
                job.drive_minutes,
                job.avoid_zone_hit,
                job.description,
                next_day_to_day,
                next_privacy,
                next_networking,
                next_fit,
                next_status,
                now,
                next_applied_at,
                target_id,
            ),
        )
    result = get_job(conn, target_id)
    if result is None:
        raise RuntimeError("Failed to read updated job record")
    return result


def update_job_monthly_net(
    conn: sqlite3.Connection, job_id: int, low: float | None, high: float | None
) -> None:
    """Store recalculated monthly take-home pay."""
    with conn:
        conn.execute(
            "UPDATE jobs SET monthly_net_min = ?, monthly_net_max = ? WHERE id = ?",
            (low, high, job_id),
        )


def update_job_review_inputs(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    enjoyability: float | None = None,
    hourly_estimate: float | None = None,
    drive_minutes_estimate: float | None = None,
) -> JobRecord:
    """Persist manual enjoyability rating and optional missing pay/drive estimates."""
    existing = get_job(conn, job_id)
    if existing is None:
        raise ValueError(f"Job {job_id} does not exist")

    updates: list[str] = ["updated_at = ?"]
    params: list[object] = [_utc_now()]

    if enjoyability is not None:
        clamped = round(max(1.0, min(10.0, float(enjoyability))), 1)
        updates.append("user_enjoyability = ?")
        params.append(clamped)
    if hourly_estimate is not None and hourly_estimate > 0:
        est = round(float(hourly_estimate), 2)
        updates.extend(["hourly_min = ?", "hourly_max = ?", "missing_pay = 0"])
        params.extend([est, est])
    if drive_minutes_estimate is not None and drive_minutes_estimate >= 0:
        updates.append("drive_minutes = ?")
        params.append(round(float(drive_minutes_estimate), 1))

    params.append(job_id)
    with conn:
        conn.execute(
            f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?",
            tuple(params),
        )
    result = get_job(conn, job_id)
    if result is None:
        raise RuntimeError(f"Failed to read job {job_id} after review input update")
    return result


_SORT_ORDER_SQL: dict[str, str] = {
    "fit": "COALESCE(ai_fit_score, -1) DESC, id ASC",
    "hourly_desc": "COALESCE(hourly_max, hourly_min, -1) DESC, id ASC",
    "pay_desc": "COALESCE(monthly_net_max, monthly_net_min, -1) DESC, id ASC",
    "drive_asc": "CASE WHEN drive_minutes IS NULL THEN 1 ELSE 0 END ASC, drive_minutes ASC, id ASC",
    "newest": "id DESC",
}


def list_jobs(
    conn: sqlite3.Connection,
    status: JobStatus | str | None = None,
    hide_unverified: bool = False,
    sort: str = "fit",
    schedule: str = "all",
    query: str = "",
) -> list[JobRecord]:
    """List jobs optionally filtered by stage, verification, schedule, keyword, and sort order."""
    clauses: list[str] = []
    params: list[object] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(str(status))
    if hide_unverified:
        clauses.append("missing_pay = 0 AND missing_hours = 0")

    clean_q = query.strip()
    if clean_q:
        columns = ("title", "company", "location_raw", "description")
        clauses.append(
            "(" + " OR ".join(f"instr(casefold({c}), ?) > 0" for c in columns) + ")"
        )
        params.extend([clean_q.casefold()] * len(columns))

    order_sql = _SORT_ORDER_SQL.get(sort, _SORT_ORDER_SQL["fit"])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM jobs {where_sql} ORDER BY {order_sql}",
        params,
    ).fetchall()
    jobs = [_row_to_job(row) for row in rows]
    if schedule in ("full_time", "part_time"):
        jobs = [job for job in jobs if job.is_full_time == (schedule == "full_time")]
    return jobs


def update_job_status(
    conn: sqlite3.Connection,
    job_id: int,
    status: JobStatus | str,
    applied_at: str | None = None,
) -> JobRecord | None:
    """Update a job's lifecycle status and optional applied_at timestamp."""
    now = _utc_now()
    next_status = str(status)
    with conn:
        if next_status == str(JobStatus.APPLIED):
            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    applied_at = COALESCE(?, applied_at, ?),
                    updated_at = ?
                WHERE id = ?
                """,
                (next_status, applied_at, now, now, job_id),
            )
        else:
            cursor = conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?",
                (next_status, now, job_id),
            )
    if cursor.rowcount == 0:
        return None
    return get_job(conn, job_id)


def update_job_enrichment(
    conn: sqlite3.Connection,
    job_id: int,
    ai_day_to_day: str | None,
    ai_privacy_note: str | None,
    ai_networking_note: str | None,
    ai_fit_score: float | None,
    ai_requirements: str | None = None,
    ai_people_score: int | None = None,
) -> JobRecord | None:
    """Persist AI enrichment notes, requirements, people score, and fit score for a job."""
    now = _utc_now()
    with conn:
        cursor = conn.execute(
            """
            UPDATE jobs
            SET ai_day_to_day = ?,
                ai_privacy_note = ?,
                ai_networking_note = ?,
                ai_requirements = ?,
                ai_people_score = ?,
                ai_fit_score = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                ai_day_to_day,
                ai_privacy_note,
                ai_networking_note,
                ai_requirements,
                ai_people_score,
                ai_fit_score,
                now,
                job_id,
            ),
        )
    if cursor.rowcount == 0:
        return None
    return get_job(conn, job_id)


def record_rejection(
    conn: sqlite3.Connection,
    job_id: int,
    rejection_input: RejectionInput,
) -> RejectionRecord:
    """Record a rejection reason for a job and transition its status to rejected."""
    now = _utc_now()
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO rejections (job_id, reason_tags_json, note, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (job_id, json.dumps(rejection_input.reason_tags), rejection_input.note, now),
        )
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?",
            (str(JobStatus.REJECTED), now, job_id),
        )
    rejection_id = cursor.lastrowid
    row = conn.execute(
        """
        SELECT r.*, j.title AS job_title, j.company AS company
        FROM rejections r
        JOIN jobs j ON j.id = r.job_id
        WHERE r.id = ?
        """,
        (rejection_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("Failed to read inserted rejection record")
    return RejectionRecord(
        id=row["id"],
        job_id=row["job_id"],
        reason_tags=json.loads(row["reason_tags_json"]),
        note=row["note"],
        created_at=row["created_at"],
        job_title=row["job_title"],
        company=row["company"],
    )


def list_recent_rejections(conn: sqlite3.Connection, limit: int = 15) -> list[RejectionRecord]:
    """Return recent rejection records with job titles and companies for prompt memory."""
    rows = conn.execute(
        """
        SELECT r.*, j.title AS job_title, j.company AS company
        FROM rejections r
        JOIN jobs j ON j.id = r.job_id
        ORDER BY r.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [
        RejectionRecord(
            id=row["id"],
            job_id=row["job_id"],
            reason_tags=json.loads(row["reason_tags_json"]),
            note=row["note"],
            created_at=row["created_at"],
            job_title=row["job_title"],
            company=row["company"],
        )
        for row in rows
    ]


def seed_pre_job_score(
    conn: sqlite3.Connection,
    job_id: int,
    score: JobScoreInput,
    weights: ScoreWeights | None = None,
) -> bool:
    """Insert a pre-application score row if one does not already exist; returns True if inserted."""
    now = _utc_now()
    weighted_total = score.weighted_total
    if weighted_total is None:
        w = weights or ScoreWeights()
        total_weight = (
            w.take_home_pay
            + w.enjoyability
            + w.travel_distance
            + w.privacy_odds
            + w.networking
        )
        if total_weight > 0:
            weighted_total = round(
                (
                    score.take_home_pay * w.take_home_pay
                    + score.enjoyability * w.enjoyability
                    + score.travel_distance * w.travel_distance
                    + score.privacy_odds * w.privacy_odds
                    + score.networking * w.networking
                )
                / total_weight,
                2,
            )
        else:
            weighted_total = 0.0

    with conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO job_scores (
                job_id, phase, take_home_pay, enjoyability, travel_distance,
                privacy_odds, networking, weighted_total, notes, updated_at
            ) VALUES (?, 'pre', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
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
    return cursor.rowcount > 0


def get_cached_geocode(
    conn: sqlite3.Connection,
    query: str,
) -> tuple[float, float, str] | None:
    """Return cached (lat, lng, display_name) for an address query, or None if missing."""
    normalized = query.strip()
    if not normalized:
        return None
    row = conn.execute(
        """
        SELECT lat, lng, display_name
        FROM geocode_cache
        WHERE LOWER(TRIM(query)) = LOWER(?)
          AND lat IS NOT NULL
          AND lng IS NOT NULL
        """,
        (normalized,),
    ).fetchone()
    if row is None:
        return None
    return (float(row["lat"]), float(row["lng"]), str(row["display_name"] or ""))


def save_cached_geocode(
    conn: sqlite3.Connection,
    query: str,
    lat: float | None,
    lng: float | None,
    display_name: str = "",
) -> None:
    """Persist a geocode lookup result in geocode_cache."""
    normalized = query.strip().lower()
    if not normalized:
        return
    now = _utc_now()
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO geocode_cache (query, lat, lng, display_name, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (normalized, lat, lng, display_name, now),
        )
