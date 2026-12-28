"""Gmail API OAuth funnel: read-only inbox sync, classification, job matching, and draft replies."""

from __future__ import annotations

import base64
import html
import json
import re
import sqlite3
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from pydantic import BaseModel

from selkie.config import Settings
from selkie.db import get_job, get_master_profile
from selkie.llm.client import LLMClient, LLMError, plain_text
from selkie.models import JobRecord, JobStatus

GMAIL_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]

EmailClassification = Literal[
    "interview_invite",
    "follow_up",
    "rejection",
    "received",
    "other",
]

_VALID_CLASSIFICATIONS: frozenset[str] = frozenset(
    {"interview_invite", "follow_up", "rejection", "received", "other"}
)

_ATS_QUERY_DOMAINS: tuple[str, ...] = (
    "greenhouse.io",
    "lever.co",
    "workday.com",
    "indeedemail.com",
    "ashbyhq.com",
    "icims.com",
)

_GENERIC_ATS_DOMAINS: frozenset[str] = frozenset(
    {
        "greenhouse.io",
        "greenhouse-mail.io",
        "lever.co",
        "workday.com",
        "myworkday.com",
        "myworkdayjobs.com",
        "indeedemail.com",
        "indeed.com",
        "ashbyhq.com",
        "icims.com",
        "smartrecruiters.com",
        "bamboohr.com",
        "jobvite.com",
        "taleo.net",
        "gmail.com",
        "outlook.com",
        "yahoo.com",
        "icloud.com",
    }
)

_REJECTION_PHRASES: tuple[str, ...] = (
    "unfortunately",
    "not moving forward",
    "moving forward with other",
    "moved forward with other",
    "not be proceeding",
    "other candidates",
    "decided not to proceed",
    "will not be moving forward",
    "unable to move forward",
    "won't be inviting",
    "not selected",
    "regret to inform",
    "position has been filled",
    "with another candidate",
    "went with another",
    "pursue other",
    "not a fit at this time",
)

_INTERVIEW_PHRASES: tuple[str, ...] = (
    "interview",
    "schedule a call",
    "schedule a time",
    "availability to chat",
    "phone screen",
    "video screen",
    "meet with our team",
    "chat with our",
    "invite you to speak",
    "calendly",
)

_FOLLOW_UP_PHRASES: tuple[str, ...] = (
    "additional information",
    "assessment",
    "next steps",
    "follow up",
    "follow-up",
    "questionnaire",
    "coding challenge",
    "background check",
    "references",
    "confirm your availability",
)

_RECEIVED_PHRASES: tuple[str, ...] = (
    "thank you for applying",
    "thanks for applying",
    "application received",
    "we received your application",
    "application has been received",
    "application submitted",
    "thank you for your interest",
)

_BOILERPLATE_RE = re.compile(
    r"(?:unfortunately,?\s*)?(?:due to [^,.!?]*,\s*)?\bwe(?:\s+are|'re)?\s+(?:cannot|can't|unable to|not able to)"
    r"\s+(?:personally\s+|individually\s+)?(?:reply|respond|get back)[^.,;!?]*"
)

_CONDITIONAL_RE = re.compile(
    r"\bif\b[^.!?]*\b(?:background|qualifications|skills|experience|profile|application|selected"
    r"|shortlisted|match|matches|fit|fits)\b|\bshould (?:you be|your)\b"
    r"|\bonly\s+(?:those|selected|shortlisted|qualified)\b"
)

_NOT_AN_INVITE_RE = re.compile(
    r"\binterview (?:tips|advice|guide|prep\w*)\b|(?:\bwill|'ll) (?:\w+ )?review\b[^.!?]*\binterview\b"
    r"|\bwhat to expect\b[^.!?]*\binterview(?: process)?\b"
    r"|\b(?:our|the) interview process (?:has|is|takes|includes|consists|works)\b"
)

_RESCHEDULE_RE = re.compile(r"reschedul|\bslot\b|\b(?:another|new|different) time\b|\b\d{1,2}(?::\d\d)?\s*[ap]\.?m\b")

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "for",
        "in",
        "job",
        "of",
        "on",
        "or",
        "part",
        "position",
        "role",
        "the",
        "time",
        "to",
        "with",
    }
)

_CORP_SUFFIX_RE = re.compile(
    r"\b(inc|incorporated|llc|ltd|corp|corporation|co|company)\.?\s*$",
    re.IGNORECASE,
)


class GmailThreadRecord(BaseModel):
    """Persisted Gmail thread synced for a tracked job application."""

    id: int | None = None
    job_id: int | None = None
    gmail_thread_id: str
    gmail_message_id: str | None = None
    sender: str = ""
    subject: str = ""
    snippet: str = ""
    received_at: str | None = None
    classification: EmailClassification = "other"
    unread: bool = True
    draft_id: str | None = None
    created_at: str | None = None
    suggestion_closed: bool = False


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _strip_em_dashes(text: str) -> str:
    return text.replace("\u2014", ", ").replace("\u2013", "-")


def _extract_sender_parts(sender: str) -> tuple[str, str, str]:
    """Return (display_name, email_address, lower_domain) parsed from a From header."""
    display_name, email_addr = parseaddr(sender or "")
    email_addr = email_addr.strip()
    domain = email_addr.rsplit("@", 1)[1].lower().strip() if "@" in email_addr else ""
    return display_name.strip(), email_addr, domain


def _is_generic_ats_domain(domain: str) -> bool:
    if not domain:
        return True
    return any(domain == ats or domain.endswith(f".{ats}") for ats in _GENERIC_ATS_DOMAINS)


def _domains_match(sender_domain: str, company_domain: str) -> bool:
    s_dom = sender_domain.lower().strip()
    c_dom = company_domain.lower().strip()
    if not s_dom or not c_dom:
        return False
    for prefix in ("www.", "mail.", "jobs.", "careers.", "recruiting."):
        if c_dom.startswith(prefix):
            c_dom = c_dom[len(prefix) :]
    return s_dom == c_dom or s_dom.endswith(f".{c_dom}")


def _meaningful_tokens(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [tok for tok in tokens if tok not in _STOP_WORDS and len(tok) >= 2]


def _classify_deterministic(subject: str, snippet: str, sender: str) -> EmailClassification:
    """Classify an application email using ordered phrase heuristics."""
    text = _BOILERPLATE_RE.sub("", f"{subject}\n{snippet}\n{sender}".lower())
    combined = " ".join(
        part for part in re.split(r"(?<=[.!?;])\s+|\n", text) if not _CONDITIONAL_RE.search(part)
    )

    # "unfortunately" also opens a request to move an interview.
    rejections = combined.replace("unfortunately", "") if _RESCHEDULE_RE.search(combined) else combined
    if any(phrase in rejections for phrase in _REJECTION_PHRASES):
        return "rejection"
    invite_text = _NOT_AN_INVITE_RE.sub("", combined)
    if any(phrase in invite_text for phrase in _INTERVIEW_PHRASES):
        return "interview_invite"
    if any(phrase in combined for phrase in _FOLLOW_UP_PHRASES):
        return "follow_up"
    if any(phrase in combined for phrase in _RECEIVED_PHRASES):
        return "received"
    return "other"


def classify_email(
    subject: str,
    snippet: str,
    sender: str,
    llm_client: LLMClient | None = None,
) -> EmailClassification:
    """Classify an email via LLM when configured, otherwise deterministic rules."""
    if llm_client is not None and llm_client.is_configured:
        system_prompt = (
            "You classify job-search emails into one category: "
            "interview_invite, follow_up, rejection, received, or other. "
            "Respond with a single JSON object containing exact key 'classification'."
        )
        user_prompt = (
            f"Sender: {sender}\n"
            f"Subject: {subject}\n"
            f"Snippet: {snippet}\n"
        )
        try:
            payload = llm_client.complete_json(system_prompt, user_prompt)
            candidate = str(payload.get("classification", "")).strip().lower()
            if candidate in _VALID_CLASSIFICATIONS:
                return candidate  # type: ignore[return-value]
            llm_client.last_error = "The AI sent no email type Selkie could read."
        except LLMError as exc:
            llm_client.last_error = str(exc)

    return _classify_deterministic(subject, snippet, sender)


def _names_company(pattern: str, company: str, text: str) -> bool:
    """A one-word name such as Target counts only when the email capitalizes it too."""
    proper = company[0].isupper() and " " not in company
    return any(not (proper and m[0][0].islower()) for m in re.finditer(pattern, text, re.IGNORECASE))


def match_email_to_job(
    conn: sqlite3.Connection,
    sender: str,
    subject: str,
    snippet: str,
) -> int | None:
    """Match an email to a tracked job by domain or company; the title only ranks those matches."""
    rows = conn.execute(
        """
        SELECT id, title, company, company_domain, status
        FROM jobs
        ORDER BY
            CASE status
                WHEN 'interviewing' THEN 0
                WHEN 'applied' THEN 1
                WHEN 'ready_to_submit' THEN 2
                WHEN 'drafting' THEN 3
                WHEN 'approved' THEN 4
                WHEN 'queued' THEN 5
                ELSE 6
            END,
            id DESC
        """
    ).fetchall()
    if not rows:
        return None

    display_name, _, sender_domain = _extract_sender_parts(sender)
    domain_usable = not _is_generic_ats_domain(sender_domain)

    subject_lower = (subject or "").lower()
    snippet_lower = (snippet or "").lower()
    display_lower = display_name.lower()
    text_haystack = f"{display_lower} {subject_lower} {snippet_lower}"
    text_tokens = set(_meaningful_tokens(f"{subject} {snippet}"))

    best_job_id: int | None = None
    best_score = 0.0

    for row in rows:
        score = 0.0
        company_matched = False
        domain_matched = False

        job_domain = (row["company_domain"] or "").strip()
        if domain_usable and job_domain and _domains_match(sender_domain, job_domain):
            score += 8.0
            domain_matched = True

        raw_company = (row["company"] or "").strip()
        if len(raw_company) >= 2:
            norm_company = re.sub(r"\s+", " ", raw_company.lower()).strip()
            short_company = _CORP_SUFFIX_RE.sub("", norm_company).strip()
            candidates = [norm_company]
            if short_company and short_company != norm_company and len(short_company) >= 3:
                candidates.append(short_company)

            for cand in candidates:
                pattern = rf"(?<!\w){re.escape(cand)}(?!\w)"
                if _names_company(pattern, raw_company, subject or ""):
                    score += 6.0
                    company_matched = True
                    break
                if _names_company(pattern, raw_company, f"{display_name} {snippet or ''}"):
                    score += 4.5
                    company_matched = True
                    break

        raw_title = (row["title"] or "").strip()
        if raw_title:
            norm_title = re.sub(r"\s+", " ", raw_title.lower()).strip()
            if len(norm_title) >= 4 and norm_title in f"{subject_lower} {snippet_lower}":
                score += 6.0
            else:
                title_tokens = _meaningful_tokens(raw_title)
                if title_tokens:
                    overlap = sum(1 for tok in title_tokens if tok in text_tokens)
                    ratio = overlap / len(title_tokens)
                    if overlap >= 2 or (len(title_tokens) == 1 and overlap == 1 and len(title_tokens[0]) >= 4):
                        score += 2.0 * overlap
                        if ratio >= 0.6:
                            score += 1.0

        if not (domain_matched or company_matched):
            continue

        if row["status"] in ("interviewing", "applied", "ready_to_submit", "approved"):
            score += 0.5

        if score > best_score:
            best_score = score
            best_job_id = int(row["id"])

    return best_job_id


def _extract_header(headers: list[dict[str, Any]], name: str) -> str:
    target = name.lower()
    for item in headers:
        if str(item.get("name", "")).lower() == target:
            return str(item.get("value", "")).strip()
    return ""


def _parse_received_at(message_dict: dict[str, Any], headers: list[dict[str, Any]]) -> str:
    explicit = message_dict.get("received_at")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    date_header = _extract_header(headers, "Date")
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except Exception:
            pass

    internal_ms = message_dict.get("internalDate")
    if internal_ms is not None:
        try:
            dt = datetime.fromtimestamp(int(internal_ms) / 1000.0, tz=UTC)
            return dt.isoformat()
        except Exception:
            pass

    return _utc_now()


def _normalize_message_dict(message_dict: dict[str, Any]) -> dict[str, Any]:
    payload = message_dict.get("payload")
    headers: list[dict[str, Any]] = []
    if isinstance(payload, dict) and isinstance(payload.get("headers"), list):
        headers = [h for h in payload["headers"] if isinstance(h, dict)]

    gmail_message_id = message_dict.get("gmail_message_id") or message_dict.get("id")
    gmail_thread_id = message_dict.get("gmail_thread_id") or message_dict.get("threadId") or gmail_message_id
    if not gmail_thread_id:
        raise ValueError("message_dict must include 'gmail_thread_id' or 'threadId'")

    sender = str(message_dict.get("sender") or _extract_header(headers, "From") or "")
    subject = str(message_dict.get("subject") or _extract_header(headers, "Subject") or "")
    snippet = html.unescape(str(message_dict.get("snippet") or ""))
    received_at = _parse_received_at(message_dict, headers)

    if "unread" in message_dict:
        unread = bool(message_dict["unread"])
    elif isinstance(message_dict.get("labelIds"), list):
        unread = "UNREAD" in message_dict["labelIds"]
    else:
        unread = True

    return {
        "gmail_thread_id": str(gmail_thread_id),
        "gmail_message_id": str(gmail_message_id) if gmail_message_id else None,
        "sender": sender,
        "subject": subject,
        "snippet": snippet,
        "received_at": received_at,
        "unread": unread,
        "draft_id": message_dict.get("draft_id"),
    }


def _row_to_thread_record(row: sqlite3.Row) -> GmailThreadRecord:
    classification = row["classification"] or "other"
    if classification not in _VALID_CLASSIFICATIONS:
        classification = "other"
    return GmailThreadRecord(
        id=row["id"],
        job_id=row["job_id"],
        gmail_thread_id=row["gmail_thread_id"],
        gmail_message_id=row["gmail_message_id"],
        sender=row["sender"] or "",
        subject=row["subject"] or "",
        snippet=row["snippet"] or "",
        received_at=row["received_at"],
        classification=classification,
        unread=bool(row["unread"]),
        draft_id=row["draft_id"],
        created_at=row["created_at"],
        suggestion_closed=bool(row["suggestion_closed"]),
    )


def suggested_status(thread: GmailThreadRecord, job: JobRecord | None) -> JobStatus | None:
    """Return the stage this email suggests for its job, or None."""
    if job is None or thread.suggestion_closed:
        return None
    if thread.classification == "interview_invite" and job.status not in (
        JobStatus.OFFER,
        JobStatus.ARCHIVED,
        JobStatus.INTERVIEWING,
    ):
        return JobStatus.INTERVIEWING
    if thread.classification == "rejection" and job.status in (JobStatus.APPLIED, JobStatus.INTERVIEWING):
        return JobStatus.REJECTED
    return None


def get_gmail_thread(conn: sqlite3.Connection, thread_record_id: int) -> GmailThreadRecord | None:
    """Fetch one synced thread record."""
    row = conn.execute("SELECT * FROM gmail_threads WHERE id = ?", (thread_record_id,)).fetchone()
    return None if row is None else _row_to_thread_record(row)


def close_suggestion(conn: sqlite3.Connection, thread_record_id: int) -> None:
    """Stop offering this email's stage suggestion."""
    with conn:
        conn.execute("UPDATE gmail_threads SET suggestion_closed = 1 WHERE id = ?", (thread_record_id,))


def ingest_email_message(
    conn: sqlite3.Connection,
    message_dict: dict[str, Any],
    llm_client: LLMClient | None = None,
) -> GmailThreadRecord:
    """Classify, match to a job, and upsert into gmail_threads. Never changes the job."""
    norm = _normalize_message_dict(message_dict)
    classification = classify_email(
        norm["subject"],
        norm["snippet"],
        norm["sender"],
        llm_client=llm_client,
    )
    matched_job_id = match_email_to_job(
        conn,
        norm["sender"],
        norm["subject"],
        norm["snippet"],
    )

    existing = conn.execute(
        "SELECT id, job_id, draft_id FROM gmail_threads WHERE gmail_thread_id = ?",
        (norm["gmail_thread_id"],),
    ).fetchone()

    job_id = matched_job_id
    if job_id is None and existing is not None:
        job_id = existing["job_id"]

    now = _utc_now()
    with conn:
        conn.execute(
            """
            INSERT INTO gmail_threads (
                job_id, gmail_thread_id, gmail_message_id, sender, subject,
                snippet, received_at, classification, unread, draft_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(gmail_thread_id) DO UPDATE SET
                job_id = COALESCE(excluded.job_id, gmail_threads.job_id),
                gmail_message_id = COALESCE(excluded.gmail_message_id, gmail_threads.gmail_message_id),
                sender = excluded.sender,
                subject = excluded.subject,
                snippet = excluded.snippet,
                received_at = excluded.received_at,
                classification = excluded.classification,
                unread = CASE
                    WHEN excluded.gmail_message_id IS gmail_threads.gmail_message_id
                    THEN MIN(gmail_threads.unread, excluded.unread)
                    ELSE excluded.unread
                END,
                draft_id = COALESCE(excluded.draft_id, gmail_threads.draft_id),
                suggestion_closed = CASE
                    WHEN excluded.gmail_message_id IS gmail_threads.gmail_message_id
                    THEN gmail_threads.suggestion_closed
                    ELSE 0
                END
            WHERE excluded.received_at >= COALESCE(gmail_threads.received_at, '')
            """,
            (
                job_id,
                norm["gmail_thread_id"],
                norm["gmail_message_id"],
                norm["sender"],
                norm["subject"],
                norm["snippet"],
                norm["received_at"],
                classification,
                1 if norm["unread"] else 0,
                norm["draft_id"],
                now,
            ),
        )

    saved = conn.execute(
        "SELECT * FROM gmail_threads WHERE gmail_thread_id = ?",
        (norm["gmail_thread_id"],),
    ).fetchone()
    if saved is None:
        raise RuntimeError("Failed to read ingested gmail_threads row")
    return _row_to_thread_record(saved)


def connect_gmail(settings: Settings) -> Path:
    """Run the one-time Google sign-in in the browser and save the Gmail token."""
    if not settings.gmail_credentials_path.exists():
        raise FileNotFoundError(str(settings.gmail_credentials_path))
    flow = InstalledAppFlow.from_client_secrets_file(
        str(settings.gmail_credentials_path), GMAIL_SCOPES
    )
    creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=180)
    settings.gmail_token_path.parent.mkdir(parents=True, exist_ok=True)
    settings.gmail_token_path.write_text(creds.to_json(), encoding="utf-8")
    return settings.gmail_token_path


def _load_gmail_credentials(settings: Settings) -> Credentials | None:
    token_path = settings.gmail_token_path
    if not token_path.exists():
        return None
    try:
        creds = Credentials.from_authorized_user_file(str(token_path), GMAIL_SCOPES)
    except Exception:
        return None

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(creds.to_json(), encoding="utf-8")
        except Exception:
            return None

    if not creds.valid:
        return None
    return creds


def _build_gmail_search_query(conn: sqlite3.Connection) -> str:
    clauses: list[str] = [f"from:({' OR '.join(_ATS_QUERY_DOMAINS)})"]

    rows = conn.execute(
        """
        SELECT DISTINCT company, company_domain
        FROM jobs
        WHERE status IN ('applied', 'interviewing', 'ready_to_submit', 'approved')
        ORDER BY id DESC
        LIMIT 15
        """
    ).fetchall()

    company_terms: list[str] = []
    seen: set[str] = set()
    for row in rows:
        domain = (row["company_domain"] or "").strip()
        if domain and not _is_generic_ats_domain(domain) and domain.lower() not in seen:
            seen.add(domain.lower())
            company_terms.append(f"from:{domain}")
        company = (row["company"] or "").strip()
        if company and company.lower() not in seen:
            seen.add(company.lower())
            safe_company = company.replace('"', "").strip()
            if safe_company:
                company_terms.append(f'"{safe_company}"')

    if company_terms:
        clauses.extend(company_terms[:15])

    return " OR ".join(clauses)


def sync_gmail_inbox(
    conn: sqlite3.Connection,
    settings: Settings,
    llm_client: LLMClient | None = None,
    max_results: int = 30,
) -> dict[str, Any]:
    """Sync relevant job-search threads from Gmail using read-only search scope."""
    creds = _load_gmail_credentials(settings)
    if creds is None:
        return {
            "connected": False,
            "synced": 0,
            "message": "Gmail not connected yet",
        }

    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    query = _build_gmail_search_query(conn)
    list_resp = (
        service.users()
        .messages()
        .list(userId="me", q=query, maxResults=max_results)
        .execute()
    )
    message_refs = list_resp.get("messages", []) or []

    ingested: list[GmailThreadRecord] = []
    for ref in message_refs:
        msg_id = ref.get("id")
        if not msg_id:
            continue
        msg_data = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=msg_id,
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            )
            .execute()
        )
        record = ingest_email_message(conn, msg_data, llm_client=llm_client)
        ingested.append(record)

    return {
        "connected": True,
        "synced": len(ingested),
        "query": query,
        "threads": [item.model_dump() for item in ingested],
    }


def _generate_reply_content(
    thread: GmailThreadRecord,
    job_title: str | None,
    company: str | None,
    candidate_name: str,
    availability_notes: str,
    llm_client: LLMClient | None = None,
) -> tuple[str, str]:
    base_subject = thread.subject.strip() or "Application follow-up"
    reply_subject = base_subject if base_subject.lower().startswith("re:") else f"Re: {base_subject}"

    if llm_client is not None and llm_client.is_configured:
        system_prompt = (
            "You draft concise, warm, professional email replies for a job applicant. "
            "Never use em dashes. Respond with a single JSON object with keys 'subject' and 'body'."
        )
        user_prompt = (
            f"Thread classification: {thread.classification}\n"
            f"Original sender: {thread.sender}\n"
            f"Original subject: {thread.subject}\n"
            f"Original snippet: {thread.snippet}\n"
            f"Role: {job_title or 'Unknown'}\n"
            f"Company: {company or 'Unknown'}\n"
            f"Candidate name: {candidate_name or 'Candidate'}\n"
            f"Candidate availability notes: {availability_notes or 'Flexible weekday availability'}\n"
        )
        try:
            payload = llm_client.complete_json(system_prompt, user_prompt)
            sub = _strip_em_dashes(plain_text(payload.get("subject"))) or reply_subject
            body = payload.get("body")
            if isinstance(body, str) and body.strip():
                return sub, _strip_em_dashes(body.strip())
            llm_client.last_error = "The AI sent no reply Selkie could read."
        except LLMError as exc:
            llm_client.last_error = str(exc)

    sign_off = candidate_name.strip() or "Best regards"
    role_phrase = f" for the {job_title} role" if job_title else ""
    company_phrase = f" at {company}" if company else ""
    avail_line = (
        f" {availability_notes.strip()}"
        if availability_notes.strip()
        else " Please let me know a few windows that work well on your end."
    )

    if thread.classification == "interview_invite":
        body = (
            f"Hello,\n\n"
            f"Thank you for reaching out regarding an interview{role_phrase}{company_phrase}. "
            f"I would be glad to speak with you.{avail_line}\n\n"
            f"Best regards,\n{sign_off}"
        )
    elif thread.classification == "follow_up":
        body = (
            f"Hello,\n\n"
            f"Thank you for the update{role_phrase}{company_phrase}. "
            f"I appreciate you sharing the next steps and will review everything promptly.\n\n"
            f"Best regards,\n{sign_off}"
        )
    else:
        body = (
            f"Hello,\n\n"
            f"Thank you for your note{role_phrase}{company_phrase}. "
            f"Please let me know if any additional details would be helpful.\n\n"
            f"Best regards,\n{sign_off}"
        )

    return reply_subject, _strip_em_dashes(body)


def _fetch_message_id_header(service: Any, gmail_message_id: str | None) -> str | None:
    """Return the Message-ID header of a Gmail message, which is not Gmail's own ID."""
    if not gmail_message_id:
        return None
    try:
        message = (
            service.users()
            .messages()
            .get(userId="me", id=gmail_message_id, format="metadata", metadataHeaders=["Message-ID"])
            .execute()
        )
    except HttpError:
        return None
    headers = (message.get("payload") or {}).get("headers") or []
    return next((h.get("value") for h in headers if h.get("name", "").lower() == "message-id"), None)


def create_gmail_draft_reply(
    conn: sqlite3.Connection,
    thread_id: int,
    settings: Settings,
    llm_client: LLMClient | None = None,
) -> dict[str, Any]:
    """Create a Gmail draft reply (never sends) and store draft_id on gmail_threads."""
    row = conn.execute(
        "SELECT * FROM gmail_threads WHERE id = ?",
        (thread_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Gmail thread record {thread_id} not found")

    thread = _row_to_thread_record(row)
    job = get_job(conn, thread.job_id) if thread.job_id is not None else None
    profile = get_master_profile(conn)

    reply_subject, reply_body = _generate_reply_content(
        thread=thread,
        job_title=job.title if job else None,
        company=job.company if job else None,
        candidate_name=profile.full_name,
        availability_notes=profile.availability_notes,
        llm_client=llm_client,
    )

    creds = _load_gmail_credentials(settings)
    if creds is None:
        return {
            "connected": False,
            "thread_id": thread_id,
            "draft_id": None,
            "subject": reply_subject,
            "body": reply_body,
            "message": "Gmail not connected yet",
        }

    _, recipient_email, _ = _extract_sender_parts(thread.sender)
    email_msg = EmailMessage()
    if recipient_email:
        email_msg["To"] = recipient_email
    email_msg["Subject"] = reply_subject
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    message_id = _fetch_message_id_header(service, thread.gmail_message_id)
    if message_id:
        email_msg["In-Reply-To"] = message_id
        email_msg["References"] = message_id
    email_msg.set_content(reply_body)

    raw_encoded = base64.urlsafe_b64encode(email_msg.as_bytes()).decode("ascii")
    draft_payload: dict[str, Any] = {
        "message": {
            "raw": raw_encoded,
            "threadId": thread.gmail_thread_id,
        }
    }

    created = (
        service.users()
        .drafts()
        .create(userId="me", body=draft_payload)
        .execute()
    )
    draft_id = str(created.get("id") or "")

    with conn:
        conn.execute(
            "UPDATE gmail_threads SET draft_id = ? WHERE id = ?",
            (draft_id, thread_id),
        )

    return {
        "connected": True,
        "thread_id": thread_id,
        "draft_id": draft_id,
        "subject": reply_subject,
        "body": reply_body,
    }


def list_gmail_threads(
    conn: sqlite3.Connection,
    unread_only: bool = False,
    job_id: int | None = None,
) -> list[GmailThreadRecord]:
    """List synced Gmail thread records with optional unread and job filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if unread_only:
        clauses.append("unread = 1")
    if job_id is not None:
        clauses.append("job_id = ?")
        params.append(job_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT * FROM gmail_threads
        {where_sql}
        ORDER BY COALESCE(received_at, created_at) DESC, id DESC
        """,
        params,
    ).fetchall()
    return [_row_to_thread_record(row) for row in rows]


def mark_thread_read(conn: sqlite3.Connection, thread_record_id: int) -> None:
    """Mark a persisted Gmail thread record as read."""
    with conn:
        conn.execute(
            "UPDATE gmail_threads SET unread = 0 WHERE id = ?",
            (thread_record_id,),
        )
