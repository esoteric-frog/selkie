"""Shared dependencies, template rendering, and navigation helpers for routes."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from collections.abc import Iterator
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator

from selkie.config import Settings
from selkie.db import get_connection, init_db
from selkie.llm.client import LLMClient


MAX_NUMBER = 1_000_000_000
MAX_NOTICE_LENGTH = 500
_NOTICE_SECRET = secrets.token_bytes(32)

_NUMBER = Form(allow_inf_nan=False, ge=-MAX_NUMBER, le=MAX_NUMBER)
FormNumber = Annotated[float, _NUMBER]
OptionalFormNumber = Annotated[float | None, _NUMBER]


def _short_form(value: object) -> object:
    """Browsers let a number box hold 1e2, which int parsing refuses."""
    return float(value) if isinstance(value, str) and "e" in value.lower() else value


FormWholeNumber = Annotated[int, BeforeValidator(_short_form), Form()]
OptionalFormWholeNumber = Annotated[int | None, BeforeValidator(_short_form), Form()]
FormScore = Annotated[float, Form(allow_inf_nan=False, ge=1, le=10)]


def get_settings_from_request(request: Request) -> Settings:
    """Return the Settings instance attached to the FastAPI app state."""
    return request.app.state.settings  # type: ignore[no-any-return]


def stage_label(status: str) -> str:
    """Name a job stage the way the pages name it."""
    return "Review" if status == "drafting" else status.replace("_", " ").capitalize()


def get_templates(request: Request) -> Jinja2Templates:
    """Return the Jinja2Templates instance attached to the FastAPI app state."""
    return request.app.state.templates  # type: ignore[no-any-return]


def get_llm_client(request: Request) -> LLMClient:
    """Construct an LLMClient from current app settings."""
    return LLMClient(get_settings_from_request(request))


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    """Yield a WAL-configured SQLite connection per request."""
    settings = get_settings_from_request(request)
    if not settings.db_path.exists():
        init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_nav_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Return badge counts for the floating left navigation rail."""
    queued_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM jobs WHERE status = 'queued'"
    ).fetchone()
    review_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM jobs WHERE status = 'drafting'"
    ).fetchone()
    ready_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM jobs WHERE status = 'ready_to_submit'"
    ).fetchone()
    unread_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM gmail_threads WHERE unread = 1"
    ).fetchone()
    return {
        "queued": int(queued_row["cnt"]) if queued_row else 0,
        "review": int(review_row["cnt"]) if review_row else 0,
        "ready_to_submit": int(ready_row["cnt"]) if ready_row else 0,
        "unread_inbox": int(unread_row["cnt"]) if unread_row else 0,
    }


def _sign_notice(notice: str) -> str:
    return hmac.new(_NOTICE_SECRET, notice.encode(), hashlib.sha256).hexdigest()


def render_page(
    request: Request,
    conn: sqlite3.Connection,
    template_name: str,
    active_nav: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a Jinja2 page template with shared nav counts and flash notice context."""
    templates = get_templates(request)
    notice = request.query_params.get("notice", "")
    key = request.query_params.get("notice_key", "")
    if not hmac.compare_digest(key.encode(), _sign_notice(notice).encode()):
        notice = ""
    payload: dict[str, Any] = {
        "active_nav": active_nav,
        "nav_counts": get_nav_counts(conn),
        "ai_problem": get_settings_from_request(request).llm_provider_problem,
        "notice": notice,
        "notice_type": request.query_params.get("notice_type", "pass"),
    }
    if context:
        payload.update(context)
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=payload,
        status_code=status_code,
    )


def redirect_with_notice(
    path: str,
    notice: str | None = None,
    notice_type: str = "pass",
    extra_params: dict[str, str] | None = None,
) -> RedirectResponse:
    """Build a 303 See Other redirect with safely encoded query parameters."""
    params: dict[str, str] = {}
    if notice:
        params["notice"] = notice[:MAX_NOTICE_LENGTH]
        params["notice_type"] = notice_type
        params["notice_key"] = _sign_notice(params["notice"])
    if extra_params:
        params.update(extra_params)
    query = urlencode(params)
    path, hash_mark, fragment = path.partition("#")
    separator = "&" if "?" in path else "?"
    target = f"{path}{separator}{query}" if query else path
    target += hash_mark + fragment
    return RedirectResponse(url=target, status_code=303)
