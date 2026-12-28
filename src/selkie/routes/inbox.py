"""Inbox funnel routes: Gmail OAuth status, read-only sync, draft replies, and mark read."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from selkie.db import get_job
from selkie.routes.deps import (
    get_db,
    get_llm_client,
    get_settings_from_request,
    redirect_with_notice,
    render_page,
)
from selkie.services.gmail import (
    _load_gmail_credentials as load_gmail_credentials,
    close_suggestion,
    connect_gmail,
    create_gmail_draft_reply,
    list_gmail_threads,
    mark_thread_read,
    suggested_status,
    sync_gmail_inbox,
)

router = APIRouter()


def _reply_previews(request: Request) -> dict[int, dict[str, Any]]:
    """Return the reply text of each draft made since the app started."""
    if not hasattr(request.app.state, "reply_previews"):
        request.app.state.reply_previews = {}
    return request.app.state.reply_previews


@router.get("/inbox")
def inbox_funnel(
    request: Request,
    preview_thread: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the Gmail inbox funnel, OAuth checklist, and thread action cards."""
    settings = get_settings_from_request(request)
    threads = list_gmail_threads(conn)

    thread_items: list[dict[str, Any]] = []
    preview_item: dict[str, Any] | None = None

    for thread in threads:
        linked_job = get_job(conn, thread.job_id) if thread.job_id is not None else None
        suggestion = suggested_status(thread, linked_job)
        thread_items.append({"thread": thread, "job": linked_job, "suggestion": suggestion})
        if preview_thread is not None and thread.id == preview_thread:
            preview_item = _reply_previews(request).get(thread.id)

    return render_page(
        request=request,
        conn=conn,
        template_name="inbox.html",
        active_nav="inbox",
        context={
            "threads": thread_items,
            "has_credentials": settings.gmail_credentials_path.exists(),
            "has_token": load_gmail_credentials(settings) is not None,
            "credentials_path": str(settings.gmail_credentials_path),
            "token_path": str(settings.gmail_token_path),
            "draft_preview": preview_item,
        },
    )


@router.post("/inbox/connect")
def connect_gmail_route(request: Request) -> RedirectResponse:
    """Run Google sign-in once and save the Gmail token."""
    settings = get_settings_from_request(request)
    try:
        connect_gmail(settings)
    except FileNotFoundError:
        return redirect_with_notice(
            "/inbox",
            notice=f"No Gmail credentials file. Save it to {settings.gmail_credentials_path} first.",
            notice_type="error",
        )
    except Exception as exc:
        return redirect_with_notice("/inbox", notice=f"Gmail sign-in failed: {exc}", notice_type="error")
    return redirect_with_notice("/inbox", notice="Gmail connected. Click Sync Gmail.", notice_type="pass")


@router.post("/inbox/sync")
def sync_inbox(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Run read-only Gmail sync and classify incoming threads."""
    settings = get_settings_from_request(request)
    llm_client = get_llm_client(request)
    try:
        result = sync_gmail_inbox(conn, settings, llm_client=llm_client)
    except Exception as exc:
        return redirect_with_notice("/inbox", notice=f"Gmail sync failed: {exc}", notice_type="error")

    if not result.get("connected"):
        return redirect_with_notice(
            "/inbox",
            notice=str(result.get("message") or "Gmail not connected yet."),
            notice_type="warn",
        )

    notice = f"Synced {result.get('synced', 0)} Gmail thread(s)."
    if llm_client.last_error:
        return redirect_with_notice(
            "/inbox",
            notice=f"{notice} AI failed, so built-in rules sorted some email. {llm_client.last_error}",
            notice_type="warn",
        )
    return redirect_with_notice("/inbox", notice=notice, notice_type="pass")


@router.post("/inbox/{thread_id}/draft-reply")
def draft_reply(
    thread_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Generate a reply draft (uploaded to Gmail Drafts when connected, never sent)."""
    settings = get_settings_from_request(request)
    llm_client = get_llm_client(request)
    try:
        result = create_gmail_draft_reply(conn, thread_id, settings, llm_client=llm_client)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        return redirect_with_notice("/inbox", notice=f"Gmail draft failed: {exc}", notice_type="error")

    _reply_previews(request)[thread_id] = result

    if result.get("connected"):
        notice = "Saved reply draft in Gmail Drafts (not sent)."
        notice_type = "pass"
    else:
        notice = "Generated offline reply preview. Connect Gmail OAuth to save directly to Gmail Drafts."
        notice_type = "warn"
    if llm_client.last_error:
        notice += f" AI failed, so this is a basic reply. {llm_client.last_error}"
        notice_type = "warn"

    return redirect_with_notice(
        "/inbox",
        notice=notice,
        notice_type=notice_type,
        extra_params={"preview_thread": str(thread_id)},
    )


@router.post("/inbox/{thread_id}/read")
def mark_inbox_thread_read(
    thread_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Mark a synced Gmail thread as read."""
    row = conn.execute("SELECT id FROM gmail_threads WHERE id = ?", (thread_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Gmail thread not found")
    mark_thread_read(conn, thread_id)
    return redirect_with_notice("/inbox", notice="Marked thread as read.", notice_type="pass")


@router.post("/inbox/{thread_id}/dismiss")
def dismiss_suggestion(
    thread_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Drop an email's stage suggestion without moving the job."""
    close_suggestion(conn, thread_id)
    return redirect_with_notice("/inbox", notice="Dismissed the suggestion.", notice_type="pass")
