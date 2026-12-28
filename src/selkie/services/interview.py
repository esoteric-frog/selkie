"""Interview preparation sheet generation and note persistence."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from selkie.db import get_job
from selkie.llm.client import LLMClient, LLMError
from selkie.models import JobRecord

CORE_INTERVIEW_QUESTIONS: list[str] = [
    "What does an average day-to-day shift look like in this role?",
    "Roughly how many people do I interact with or see on a typical day?",
    "What does an ideal employee for this role look like?",
    "Who am I going to be interacting with on a day-to-day basis?",
    "Can I talk to someone who currently has this job or has had this job?",
    "Are you looking for someone who operates well within the existing system, or someone who also proposes better ways to do the job with the same output? How much systemic freedom or initiative are you open to (from organizing and labeling up to hardware or software improvements)?",
    "How is the current team around this role? Do people pull their weight and work well together?",
    "What are the realistic weekly hours, schedule flexibility, and take-home expectations for someone starting out?",
]


class InterviewPrepRecord(BaseModel):
    """Persisted interview prep sheet combining standing and role-specific questions."""

    job_id: int
    core_questions: list[str] = Field(default_factory=list)
    role_questions: list[str] = Field(default_factory=list)
    user_notes: str = ""
    updated_at: str | None = None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _strip_em_dashes(text: str) -> str:
    return text.replace("\u2014", ", ").replace("\u2013", "-")


def _build_deterministic_role_questions(job: JobRecord) -> list[str]:
    """Generate 4 tailored questions from job metadata, missing fields, and keywords."""
    questions: list[str] = []
    text = f"{job.title} {job.company or ''} {job.description or ''}".lower()
    role_label = job.title.strip() or "this role"

    if job.missing_pay or job.hourly_min is None:
        questions.append(
            f"The posting for {role_label} does not list exact pay. What is the starting hourly rate, pay cadence, and any training pay structure?"
        )

    if job.missing_hours or job.hours_per_week_min is None:
        questions.append(
            f"The listing leaves weekly hours open. How many hours per week are typical for {role_label}, and how far ahead are shifts scheduled?"
        )

    if any(kw in text for kw in ("archive", "library", "catalog", "records", "museum", "inventory", "data")):
        questions.append(
            f"Which tools, databases, or cataloging systems does {role_label} use most, and how much time is spent on physical vs. computer work?"
        )

    if any(kw in text for kw in ("front desk", "reception", "customer", "retail", "visitor", "guest", "member")):
        questions.append(
            f"What do busy periods vs. quiet periods look like for {role_label}, and how are unexpected visitor or customer requests handled?"
        )

    if any(kw in text for kw in ("lab", "studio", "workshop", "research", "assistant", "coordinator")):
        questions.append(
            f"What does training and onboarding look like during the first two weeks of {role_label}, and when do people start handling tasks independently?"
        )

    if any(kw in text for kw in ("drive", "travel", "delivery", "field", "errand", "remote", "hybrid")):
        questions.append(
            f"Are there travel, equipment, or mileage expectations for {role_label}, and how are those reimbursed or provided?"
        )

    fallback_pool = [
        f"What are the most common bottlenecks or recurring pain points someone in {role_label} runs into during a normal week?",
        f"If you look back at people who succeeded in {role_label} over their first 90 days, what habits set them apart?",
        f"How is feedback shared with {role_label} during the first month, and who signs off on day-to-day priorities?",
        f"Are there seasonal busy cycles or occasional weekend hours expected for {role_label}?",
    ]

    for candidate in fallback_pool:
        if len(questions) >= 4:
            break
        if candidate not in questions:
            questions.append(candidate)

    return [_strip_em_dashes(q) for q in questions[:4]]


def _generate_role_questions_with_llm(
    job: JobRecord,
    llm_client: LLMClient,
) -> list[str] | None:
    system_prompt = (
        "You prepare practical, direct interview questions for a candidate evaluating a part-time role. "
        "Generate exactly 4 concise role-specific questions tailored to the posting and any missing pay or hours details. "
        "Avoid generic filler and never use em dashes. "
        "Respond with a single JSON object containing exact key 'role_questions' (list of 4 strings)."
    )
    user_prompt = (
        f"Title: {job.title}\n"
        f"Company: {job.company or 'Unknown'}\n"
        f"Missing pay: {job.missing_pay}\n"
        f"Missing hours: {job.missing_hours}\n"
        f"Hourly min/max: {job.hourly_min} / {job.hourly_max}\n"
        f"Weekly hours min/max: {job.hours_per_week_min} / {job.hours_per_week_max}\n"
        f"Description:\n{(job.description or 'No description provided.')[:3000]}\n"
    )
    try:
        payload = llm_client.complete_json(system_prompt, user_prompt)
        raw_list = payload.get("role_questions")
        cleaned = [
            _strip_em_dashes(item.strip())
            for item in (raw_list if isinstance(raw_list, list) else [])
            if isinstance(item, str) and item.strip()
        ]
    except LLMError as exc:
        llm_client.last_error = str(exc)
        return None
    if not cleaned:
        llm_client.last_error = "The AI sent no questions Selkie could read."
        return None
    return cleaned[:4]


def _row_to_prep_record(row: sqlite3.Row) -> InterviewPrepRecord:
    return InterviewPrepRecord(
        job_id=row["job_id"],
        core_questions=json.loads(row["core_questions_json"]),
        role_questions=json.loads(row["role_questions_json"]),
        user_notes=row["user_notes"] or "",
        updated_at=row["updated_at"],
    )


def generate_interview_prep(
    conn: sqlite3.Connection,
    job_id: int,
    llm_client: LLMClient | None = None,
) -> InterviewPrepRecord:
    """Seed the 8 standing questions plus 4 role-specific questions and persist."""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found")

    core_questions = list(CORE_INTERVIEW_QUESTIONS)
    role_questions: list[str] | None = None
    if llm_client is not None and llm_client.is_configured:
        role_questions = _generate_role_questions_with_llm(job, llm_client)

    deterministic = _build_deterministic_role_questions(job)
    if role_questions is None and llm_client is not None and llm_client.last_error:
        previous = get_interview_prep(conn, job_id)
        role_questions = (previous.role_questions if previous else []) or None
    if role_questions is None:
        role_questions = deterministic
    elif len(role_questions) < 4:
        for fallback_q in deterministic:
            if len(role_questions) >= 4:
                break
            if fallback_q not in role_questions:
                role_questions.append(fallback_q)

    now = _utc_now()
    with conn:
        conn.execute(
            """
            INSERT INTO interview_prep (
                job_id, core_questions_json, role_questions_json, user_notes, updated_at
            ) VALUES (?, ?, ?, '', ?)
            ON CONFLICT(job_id) DO UPDATE SET
                core_questions_json = excluded.core_questions_json,
                role_questions_json = excluded.role_questions_json,
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                json.dumps(core_questions),
                json.dumps(role_questions[:4]),
                now,
            ),
        )

    saved = get_interview_prep(conn, job_id)
    if saved is None:
        raise RuntimeError(f"Failed to read interview_prep for job {job_id}")
    return saved


def get_interview_prep(conn: sqlite3.Connection, job_id: int) -> InterviewPrepRecord | None:
    """Fetch persisted interview prep for a job, or None if not generated yet."""
    row = conn.execute(
        "SELECT * FROM interview_prep WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_prep_record(row)


def save_interview_notes(
    conn: sqlite3.Connection,
    job_id: int,
    user_notes: str,
) -> InterviewPrepRecord:
    """Persist interview notes for a job, creating the prep row if needed."""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found")

    now = _utc_now()
    with conn:
        conn.execute(
            """
            INSERT INTO interview_prep (
                job_id, core_questions_json, role_questions_json, user_notes, updated_at
            ) VALUES (?, ?, '[]', ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                user_notes = excluded.user_notes,
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                json.dumps(CORE_INTERVIEW_QUESTIONS),
                user_notes,
                now,
            ),
        )

    saved = get_interview_prep(conn, job_id)
    if saved is None:
        raise RuntimeError(f"Failed to read saved interview notes for job {job_id}")
    return saved
