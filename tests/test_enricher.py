"""Tests for job enrichment prompt building, fallback enrichment, and LLM client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from selkie.config import Settings
from selkie.db import get_job, init_db, get_connection, record_rejection, upsert_job
from selkie.llm import LLMClient
from selkie.models import JobRecord, RejectionInput, UserPreferences
from selkie.services.enricher import build_enrichment_prompt, enrich_job


def test_prompt_includes_recent_rejection_reasons(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        rejected_job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:rej-1",
                title="Mall Kiosk Associate",
                company="Bright Gadgets",
                description="High-traffic mall sales.",
            ),
        )
        assert rejected_job.id is not None
        rejection = record_rejection(
            conn,
            rejected_job.id,
            RejectionInput(reason_tags=["crowded", "sales_pressure"], note="Too noisy and commission heavy"),
        )

        target_job = JobRecord(
            title="Archive Assistant",
            company="Historical Society",
            hourly_min=18.0,
            hours_per_week_min=16.0,
            monthly_net_min=1060.8,
            monthly_net_max=1060.8,
            drive_minutes=22.0,
            description="Organize manuscripts and scan historical photos.",
        )
        system_prompt, user_prompt = build_enrichment_prompt(
            target_job, UserPreferences(), [rejection]
        )

        assert "json" in system_prompt.lower()
        assert "Mall Kiosk Associate" in user_prompt
        assert "Bright Gadgets" in user_prompt
        assert "crowded, sales_pressure" in user_prompt
        assert "Too noisy and commission heavy" in user_prompt
    finally:
        conn.close()


def test_fallback_enricher_populates_job_and_seeds_pre_score_once(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    conn = get_connection(db_path)
    try:
        job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:lib-1",
                title="Library Archive Assistant",
                company="City Library",
                hourly_min=18.0,
                hourly_max=20.0,
                hours_per_week_min=16.0,
                hours_per_week_max=20.0,
                monthly_net_min=1060.8,
                monthly_net_max=1473.32,
                drive_minutes=24.0,
                description="Quiet independent back-office catalog and archive scanning role.",
            ),
        )
        assert job.id is not None

        client = LLMClient(Settings(_env_file=None, llm_provider="anthropic"))
        assert client.is_configured is False

        enriched = enrich_job(conn, job.id, client)
        assert enriched.ai_day_to_day is not None and "Library Archive Assistant" in enriched.ai_day_to_day
        assert enriched.ai_privacy_note is not None and "independent" in enriched.ai_privacy_note.lower()
        assert enriched.ai_networking_note is not None
        assert enriched.ai_fit_score is not None and 1.0 <= enriched.ai_fit_score <= 10.0

        score_rows = conn.execute(
            "SELECT * FROM job_scores WHERE job_id = ? AND phase = 'pre'", (job.id,)
        ).fetchall()
        assert len(score_rows) == 1
        assert score_rows[0]["weighted_total"] is not None

        with conn:
            conn.execute(
                "UPDATE job_scores SET enjoyability = 9.9, notes = 'user edited' WHERE job_id = ? AND phase = 'pre'",
                (job.id,),
            )

        enrich_job(conn, job.id, client)
        after_rows = conn.execute(
            "SELECT * FROM job_scores WHERE job_id = ? AND phase = 'pre'", (job.id,)
        ).fetchall()
        assert len(after_rows) == 1
        assert after_rows[0]["enjoyability"] == pytest.approx(9.9)
        assert after_rows[0]["notes"] == "user edited"
    finally:
        conn.close()


def test_configured_llm_client_strips_fences_and_updates_job(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)

    def mock_anthropic(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-api-key") == "test-key"
        payload = {
            "ai_day_to_day": "Calm morning cataloging shifts.",
            "ai_privacy_note": "Solo desk work in the archives wing.",
            "ai_networking_note": "Collaborate with local curators.",
            "ai_fit_score": 8.6,
            "take_home_pay": 8.0,
            "enjoyability": 9.0,
            "travel_distance": 8.5,
            "privacy_odds": 9.5,
            "networking": 8.0,
            "notes": "Strong match",
        }
        body = {
            "content": [
                {"type": "text", "text": f"```json\n{json.dumps(payload)}\n```"}
            ]
        }
        return httpx.Response(200, json=body)

    settings = Settings(_env_file=None, llm_provider="anthropic", anthropic_api_key="test-key")
    llm_client = LLMClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(mock_anthropic)))
    assert llm_client.is_configured is True

    conn = get_connection(db_path)
    try:
        job = upsert_job(
            conn,
            JobRecord(external_id="indeed:llm-1", title="Museum Aide", company="Coastal Museum"),
        )
        assert job.id is not None

        enriched = enrich_job(conn, job.id, llm_client)
        assert enriched.ai_day_to_day == "Calm morning cataloging shifts."
        assert enriched.ai_fit_score == pytest.approx(8.6)
        persisted = get_job(conn, job.id)
        assert persisted is not None
        assert persisted.ai_privacy_note == "Solo desk work in the archives wing."
    finally:
        conn.close()


def test_fallback_overview_skips_wage_boilerplate_and_extracts_duties(tmp_path: Path) -> None:
    db_path = tmp_path / "selkie.db"
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        job = upsert_job(
            conn,
            JobRecord(
                external_id="indeed:boiler-1",
                title="Cart Attendant",
                company="Walmart",
                description=(
                    "Hourly Wage: $16 - $29 per hour. The actual hourly rate will equal or exceed minimum wage. "
                    "We offer competitive pay and 401k benefits. "
                    "Responsibilities: Collect shopping carts from the parking lot and keep entrances stocked. "
                    "Assist customers with loading heavy items into their vehicles."
                ),
            ),
        )
        assert job.id is not None
        enriched = enrich_job(conn, job.id, LLMClient(Settings(_env_file=None, llm_provider="anthropic")))
        assert enriched.ai_day_to_day is not None
        assert "Collect shopping carts" in enriched.ai_day_to_day
        assert "Hourly Wage" not in enriched.ai_day_to_day
    finally:
        conn.close()
