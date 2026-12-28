"""Behavior tests for the fourth jobs tester report: shift hours, pay ranges, labels, samples."""

from __future__ import annotations

from pathlib import Path

import pytest

from selkie.db import get_connection, list_jobs
from selkie.models import JobRecord, JobStatus
from selkie.services.scraper import parse_hours_from_description
from test_web_app import _make_client


def _jobs(db_path: Path) -> list[JobRecord]:
    conn = get_connection(db_path)
    try:
        return list_jobs(conn)
    finally:
        conn.close()


def _add(client, description: str) -> None:
    client.post(
        "/jobs/add",
        data={"url": "https://ex.com/p1", "title": "Clerk", "description": description},
    )


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("8-12 hour shifts, 3 days a week", (None, None)),
        ("8 to 12 hr shift available", (None, None)),
        ("10-12 hour long shifts", (None, None)),
        ("8-12 hour shifts, 24-36 hours per week", (24.0, 36.0)),
        ("12-16 hours, shifts vary", (12.0, 16.0)),
    ],
)
def test_shift_length_is_not_weekly_hours(
    text: str, hours: tuple[float | None, float | None]
) -> None:
    assert parse_hours_from_description(text) == hours


@pytest.mark.parametrize(
    ("text", "pay"),
    [
        ("Pay: $20/hour - 30 hours a week.", (20.0, 20.0)),
        ("$18 per hour to 25 hours per week", (18.0, 18.0)),
        ("$20/hour - 30 to 40 hours weekly", (20.0, 20.0)),
        ("$20/hr - 30+ hrs", (20.0, 20.0)),
        ("$20 an hour - 30 hour work week", (20.0, 20.0)),
        ("$20-25 hr", (20.0, 25.0)),
        ("$20 - $30/hour", (20.0, 30.0)),
        ("$20/hour to $30/hour, 30 hours a week", (20.0, 30.0)),
    ],
)
def test_weekly_hours_are_not_top_pay(
    tmp_path: Path, text: str, pay: tuple[float, float]
) -> None:
    client, settings = _make_client(tmp_path)
    _add(client, text)
    job = _jobs(settings.db_path)[0]
    assert (job.hourly_min, job.hourly_max) == pay


@pytest.mark.parametrize(
    ("description", "label"),
    [
        ("40 hours per week, $25/hr", "Full-time"),
        ("15 hours per week, $25/hr", "Part-time"),
        ("$25/hr", None),
    ],
)
def test_card_schedule_label_follows_hours(
    tmp_path: Path, description: str, label: str | None
) -> None:
    client, _ = _make_client(tmp_path)
    _add(client, description)
    page = client.get("/").text
    card = page.split('class="meta-line"', 1)[1].split("</p>", 1)[0]
    for option in ("Full-time", "Part-time"):
        assert (option in card) == (option == label)


def test_sample_jobs_respect_blocked_title_words(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    client.post("/settings/blocked-titles", data={"words": "assistant"})
    client.post("/jobs/seed-sample")
    statuses = {job.title: job.status for job in _jobs(settings.db_path)}
    assert len(statuses) == 5
    for title, status in statuses.items():
        expected = JobStatus.REJECTED if "Assistant" in title else JobStatus.QUEUED
        assert status == expected, title
