"""Honest resume tailoring engine with RenderCV PDF compilation."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, ValidationError
from rendercv.schema.models.cv.cv import email_validator, phone_validator

from selkie.db import get_job, get_master_profile
from selkie.llm.client import LLMClient, LLMError
from selkie.models import (
    EducationItem,
    ExperienceItem,
    JobRecord,
    JobStatus,
    MasterProfile,
    ProjectItem,
    populate_profile_item_ids,
)

logger = logging.getLogger(__name__)

_EXACT_DATE_RE = re.compile(r"^(?:\d{4}|\d{4}-\d{2}|\d{4}-\d{2}-\d{2})$")
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_TYPST_TRIGGER_RE = re.compile(r"#(?=[^\s\d,.;:!?/)|])|\$(?=\$)|<(?=[A-Za-z!/?])")
_AUTOLINK_RE = re.compile(r"<([^<>]*(?:@|://)[^<>]*)>")
_LINK_JOINT_RE = re.compile(r"\](?=[(:])")
_LINE_MARKER_RE = re.compile(r"^[ \t]*(?:(?:[-+*\u2022]|=+)[ \t]+)+", re.MULTILINE)
_NUMBERED_LINE_RE = re.compile(r"^([ \t]*\d+)(?=[.)][ \t])", re.MULTILINE)
_STOPWORDS = frozenset(
    {
        "and",
        "are",
        "for",
        "from",
        "has",
        "have",
        "into",
        "our",
        "part",
        "role",
        "that",
        "the",
        "their",
        "this",
        "time",
        "with",
        "will",
        "work",
        "you",
        "your",
    }
)


class SourceTraceEntry(BaseModel):
    """Maps a tailored resume statement back to an exact canonical profile source."""

    section: str
    source_id: str
    original_text: str
    tailored_text: str


class TailoredAnswer(BaseModel):
    """Tailored application question and grounded answer."""

    question: str
    answer: str


class ResumeDraftResult(BaseModel):
    """Persisted tailored resume draft with source trace, Q&A, and compiled artifacts."""

    id: int | None = None
    job_id: int
    rendercv_yaml: str
    source_trace: list[SourceTraceEntry] = Field(default_factory=list)
    answers: list[TailoredAnswer] = Field(default_factory=list)
    pdf_path: str | None = None
    preview_png_path: str | None = None
    approved_at: str | None = None
    hand_edited: bool = False
    created_at: str | None = None


def _utc_now() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(UTC).isoformat()


def _collect_valid_source_ids(profile: MasterProfile) -> set[str]:
    """Collect all valid canonical source IDs from a MasterProfile."""
    populate_profile_item_ids(profile)
    valid_ids: set[str] = {"summary", "skills"}
    for exp in profile.experience:
        if exp.id:
            valid_ids.add(exp.id)
    for proj in profile.projects:
        if proj.id:
            valid_ids.add(proj.id)
    for edu in profile.education:
        if edu.id:
            valid_ids.add(edu.id)
    return valid_ids


def validate_source_trace(profile: MasterProfile, trace: list[SourceTraceEntry]) -> None:
    """Raise ValueError if any trace entry references a source_id absent from profile."""
    valid_ids = _collect_valid_source_ids(profile)
    for entry in trace:
        source_id = entry.source_id.strip()
        if not source_id or source_id not in valid_ids:
            raise ValueError(
                f"Invalid source_id '{entry.source_id}' in section '{entry.section}'. "
                f"Every tailored item must map to a canonical MasterProfile source ID."
            )


def normalize_email(raw_email: str) -> str | None:
    """Return a RenderCV-valid email string or None if blank or invalid."""
    cleaned = raw_email.strip()
    if not cleaned:
        return None
    try:
        validated = email_validator.validate_python(cleaned)
        return str(validated)
    except ValidationError:
        return None


def _normalize_phone(raw_phone: str) -> tuple[str | None, str | None]:
    """Return (rendercv_phone, fallback_display_phone) for RenderCV header compatibility."""
    cleaned = raw_phone.strip()
    if not cleaned:
        return None, None

    digits = re.sub(r"\D", "", cleaned)
    candidates = [cleaned]
    if not cleaned.startswith("+"):
        if len(digits) == 10:
            candidates.append(f"+1-{digits[:3]}-{digits[3:6]}-{digits[6:]}")
        elif len(digits) == 11 and digits.startswith("1"):
            candidates.append(f"+1-{digits[1:4]}-{digits[4:7]}-{digits[7:]}")

    for candidate in candidates:
        try:
            validated = phone_validator.validate_python(candidate)
            return str(validated).replace("tel:", ""), None
        except ValidationError:
            continue

    return None, cleaned


def _normalize_exact_date(raw_date: str, allow_present: bool = False) -> str | None:
    """Normalize a date string to YYYY, YYYY-MM, YYYY-MM-DD, or 'present' if valid."""
    cleaned = raw_date.strip()
    if not cleaned:
        return None
    if allow_present and cleaned.lower() in {"present", "current", "now", "ongoing"}:
        return "present"
    if _EXACT_DATE_RE.match(cleaned):
        return cleaned
    return None


def _check_dates(start: str | None, end: str | None, label: str) -> None:
    """Raise ValueError naming the profile entry whose dates RenderCV would reject."""
    today = datetime.now(UTC).date()
    parsed: dict[str, date] = {}
    for name, value in (("start", start), ("end", end)):
        if value and value != "present":
            try:
                parsed[name] = date.fromisoformat(f"{value}-01-01"[:10])
            except ValueError:
                raise ValueError(f"{label}: {name} date {value} is not a real date.") from None
    if "start" not in parsed:
        return
    if "end" in parsed and start[: len(end)] > end[: len(start)]:
        raise ValueError(f"{label}: start date {start} is after the end date {end}.")
    if end == "present" and parsed["start"] > today:
        raise ValueError(f"{label}: start date {start} is in the future. Add an end date or fix it.")


def _build_date_fields(start_raw: str, end_raw: str, label: str) -> dict[str, str]:
    """Build RenderCV-compatible date fields without failing on freeform dates."""
    start_norm = _normalize_exact_date(start_raw, allow_present=False)
    end_norm = _normalize_exact_date(end_raw, allow_present=True)
    _check_dates(start_norm, end_norm or (None if end_raw.strip() else "present"), label)

    # RenderCV reads "2024" as January and prints months from it, so only full months go in as dates.
    start_has_month = bool(start_norm) and len(start_norm) > 4
    if start_has_month and end_norm and (end_norm == "present" or (len(end_norm) > 4 and start_norm <= end_norm)):
        return {"start_date": start_norm, "end_date": end_norm}
    if start_has_month and not end_raw.strip():
        return {"start_date": start_norm, "end_date": "present"}

    parts = [_shown_date(part) for part in (start_raw.strip(), end_raw.strip()) if part]
    if start_raw.strip() and not end_raw.strip():
        parts.append("present")
    return {"date": " \u2013 ".join(parts)} if parts else {}


def _shown_date(raw: str) -> str:
    """Write "2020-05" as "May 2020" and leave other text as typed."""
    exact = _normalize_exact_date(raw)
    if exact is None or len(exact) == 4:
        return raw
    return date.fromisoformat(f"{exact}-01"[:10]).strftime("%b %Y")


_HTTP_URL_ADAPTER = TypeAdapter(HttpUrl)


def _is_valid_http_url(url: str) -> bool:
    """Check whether a string is a valid HTTP(S) URL for RenderCV Markdown links."""
    cleaned = url.strip()
    if not cleaned:
        return False
    try:
        _HTTP_URL_ADAPTER.validate_python(cleaned)
        return cleaned.startswith(("http://", "https://"))
    except ValidationError:
        return False


def _index_tailored_items(
    raw_items: Any,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Normalize tailored section items into a source_id lookup and ordered ID list."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    if isinstance(raw_items, dict):
        for source_id, value in raw_items.items():
            sid = str(source_id).strip()
            if not sid:
                continue
            if isinstance(value, list):
                by_id[sid] = {"highlights": [str(v) for v in value if str(v).strip()]}
            elif isinstance(value, dict):
                by_id[sid] = value
            order.append(sid)
    elif isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("source_id") or item.get("id") or "").strip()
            if not sid:
                continue
            by_id[sid] = item
            order.append(sid)

    return by_id, order


def _prioritize_by_order(items: list[Any], order: list[str]) -> list[Any]:
    """Order profile items according to tailored ID order while keeping remaining items."""
    if not order:
        return list(items)
    rank = {sid: idx for idx, sid in enumerate(order)}
    return sorted(items, key=lambda item: rank.get(item.id, len(rank)))


def _plain_text(value: Any, keep: tuple[str, ...] = ("url", "id", "source_id")) -> Any:
    """Make words render as written: RenderCV runs #code, $$math$$, raw spans and HTML as Typst."""
    if isinstance(value, str):
        value, found = value.replace("`", "'"), 1
        while found:
            value, found = _AUTOLINK_RE.subn(r"\1", value)
        value = _LINK_JOINT_RE.sub("]\u2060", value)
        value = _NUMBERED_LINE_RE.sub("\\1\u2060", _LINE_MARKER_RE.sub("", value))
        value = _TYPST_TRIGGER_RE.sub(lambda m: m.group(0) + "\u2060", value)
        return value.replace("*", "\\*")
    if isinstance(value, list):
        return [_plain_text(item, keep) for item in value]
    if isinstance(value, dict):
        return {
            _plain_text(key, keep): item if key in keep else _plain_text(item, keep) for key, item in value.items()
        }
    return value


def _link_target(url: str) -> str:
    """The link is written inside a Typst string, so nothing may end that string or the link."""
    return re.sub(r'["\\<>\[\] ]', lambda m: f"%{ord(m.group(0)):02X}", url.strip())


def _curly_quotes(text: str) -> str:
    """RenderCV puts the name inside a Typst string, where a straight quote ends the string."""
    return re.sub(r'"([^"]*)"', "\u201c\\1\u201d", text).replace('"', "\u201d")


def build_rendercv_yaml(profile: MasterProfile, tailored_sections: dict[str, Any]) -> str:
    """Build a valid RenderCV v2.8 YAML document from a canonical profile and tailored sections."""
    populate_profile_item_ids(profile)
    profile = MasterProfile.model_validate(_plain_text(profile.model_dump()))
    tailored_sections = _plain_text(tailored_sections, keep=())

    cv: dict[str, Any] = {
        "name": _curly_quotes(profile.full_name.replace("\\", "").strip()) or "Candidate",
    }
    if profile.location.strip():
        cv["location"] = profile.location.strip()

    normalized_email = normalize_email(profile.email)
    if normalized_email:
        cv["email"] = normalized_email

    normalized_phone, fallback_phone = _normalize_phone(profile.phone)
    if normalized_phone:
        cv["phone"] = normalized_phone
    elif fallback_phone:
        cv["custom_connections"] = [
            {
                "fontawesome_icon": "phone",
                "placeholder": fallback_phone,
                "url": None,
            }
        ]

    sections: dict[str, Any] = {}

    raw_summary = tailored_sections.get("summary")
    summary_text = (
        str(raw_summary).strip()
        if raw_summary is not None
        else profile.summary.strip()
    )
    if summary_text:
        sections["Summary"] = [summary_text]

    exp_overrides, exp_order = _index_tailored_items(tailored_sections.get("experience"))
    ordered_experience = _prioritize_by_order(profile.experience, exp_order)
    if ordered_experience:
        exp_entries: list[dict[str, Any]] = []
        for exp in ordered_experience:
            override = exp_overrides.get(exp.id, {})
            raw_highlights = override.get("highlights")
            highlights = (
                [str(h).strip() for h in raw_highlights if str(h).strip()]
                if isinstance(raw_highlights, list)
                else [h.strip() for h in exp.highlights if h.strip()]
            )
            entry: dict[str, Any] = {
                "company": exp.company.strip() or "Employer",
                "position": exp.title.strip() or "Role",
            }
            if exp.location.strip():
                entry["location"] = exp.location.strip()
            entry.update(_build_date_fields(exp.start_date, exp.end_date, f"Experience '{exp.title} at {exp.company}'"))
            if highlights:
                entry["highlights"] = highlights
            exp_entries.append(entry)
        sections["Experience"] = exp_entries

    proj_overrides, proj_order = _index_tailored_items(tailored_sections.get("projects"))
    ordered_projects = _prioritize_by_order(profile.projects, proj_order)
    if ordered_projects:
        proj_entries: list[dict[str, Any]] = []
        for proj in ordered_projects:
            override = proj_overrides.get(proj.id, {})
            raw_summary_override = override.get("summary")
            proj_summary = (
                str(raw_summary_override).strip()
                if raw_summary_override is not None
                else proj.summary.strip()
            )
            raw_highlights = override.get("highlights")
            highlights = (
                [str(h).strip() for h in raw_highlights if str(h).strip()]
                if isinstance(raw_highlights, list)
                else [h.strip() for h in proj.highlights if h.strip()]
            )
            display_name = (
                f"[{proj.name.strip()}]({_link_target(proj.url)})"
                if _is_valid_http_url(proj.url)
                else (proj.name.strip() or "Project")
            )
            entry = {"name": display_name}
            if proj_summary:
                entry["summary"] = proj_summary
            if highlights:
                entry["highlights"] = highlights
            proj_entries.append(entry)
        sections["Projects"] = proj_entries

    edu_overrides, edu_order = _index_tailored_items(tailored_sections.get("education"))
    ordered_education = _prioritize_by_order(profile.education, edu_order)
    if ordered_education:
        edu_entries: list[dict[str, Any]] = []
        for edu in ordered_education:
            override = edu_overrides.get(edu.id, {})
            raw_highlights = override.get("highlights")
            highlights = (
                [str(h).strip() for h in raw_highlights if str(h).strip()]
                if isinstance(raw_highlights, list)
                else [h.strip() for h in edu.highlights if h.strip()]
            )
            entry = {
                "institution": edu.institution.strip() or "Institution",
                "area": edu.area.strip() or edu.degree.strip(),
            }
            if edu.area.strip() and edu.degree.strip():
                entry["degree"] = edu.degree.strip()
            entry.update(_build_date_fields(edu.start_date, edu.end_date, f"Education '{edu.institution}'"))
            if highlights:
                entry["highlights"] = highlights
            edu_entries.append(entry)
        sections["Education"] = edu_entries

    raw_skills = tailored_sections.get("skills")
    if isinstance(raw_skills, list) and raw_skills and all(isinstance(s, dict) for s in raw_skills):
        skill_entries = [
            {
                "label": str(item.get("label", "Skills")).strip() or "Skills",
                "details": str(item.get("details", "")).strip(),
            }
            for item in raw_skills
            if str(item.get("details", "")).strip()
        ]
        if skill_entries:
            sections["Skills"] = skill_entries
    else:
        skill_list = (
            [str(s).strip() for s in raw_skills if str(s).strip()]
            if isinstance(raw_skills, list)
            else [s.strip() for s in profile.skills if s.strip()]
        )
        if skill_list:
            sections["Skills"] = [
                {
                    "label": "Core Skills",
                    "details": ", ".join(skill_list),
                }
            ]

    if not sections:
        sections["Summary"] = ["Candidate profile"]

    cv["sections"] = sections
    document = {
        "cv": cv,
        "design": {
            "theme": "classic",
        },
    }
    if profile.phone.strip().startswith("+"):
        document["design"]["header"] = {"connections": {"phone_number_format": "international"}}
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)


def compile_rendercv_pdf(
    rendercv_yaml: str,
    output_dir: Path,
    slug: str,
) -> tuple[Path, Path | None]:
    """Write RenderCV YAML to disk and compile it into a PDF and optional PNG preview."""
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", slug).strip("-") or "resume"
    output_dir.mkdir(parents=True, exist_ok=True)

    yaml_path = output_dir / f"{safe_slug}.yaml"
    yaml_path.write_text(rendercv_yaml, encoding="utf-8")

    pdf_filename = f"{safe_slug}.pdf"
    png_filename = f"{safe_slug}.png"
    build_dir = output_dir / f"{safe_slug}_build"

    cmd = [
        sys.executable,
        "-m",
        "rendercv",
        "render",
        str(yaml_path),
        "-o",
        str(build_dir),
        "-pdf",
        pdf_filename,
        "-png",
        png_filename,
        "-nomd",
        "-nohtml",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        logger.error("RenderCV failed (exit %s): %s", proc.returncode, detail)
        bad = re.search(r"unknown variable: (\S+)|\b((?:cv|design)\.[\w.]+)", detail)
        where = f'the text near "{bad.group(1) or bad.group(2)}"' if bad else "your latest profile or resume text"
        raise RuntimeError(f"Selkie could not make the PDF. Change {where} and try again.")

    pdf_path = output_dir / pdf_filename
    if not pdf_path.exists():
        raise RuntimeError(f"RenderCV completed without generating expected PDF at {pdf_path}")

    png_candidates = [
        output_dir / f"{safe_slug}_1.png",
        output_dir / png_filename,
        *sorted(output_dir.glob(f"{safe_slug}*.png")),
    ]
    preview_png_path = next((candidate for candidate in png_candidates if candidate.exists()), None)
    return pdf_path, preview_png_path


def _extract_keywords(text: str) -> set[str]:
    """Extract normalized non-stopword keywords from text for deterministic overlap scoring."""
    return {word for word in _WORD_RE.findall(text.lower()) if word not in _STOPWORDS}


def _keyword_score(text: str, job_keywords: set[str]) -> int:
    """Count overlapping keywords between candidate text and target job keywords."""
    if not job_keywords:
        return 0
    return len(_extract_keywords(text) & job_keywords)


def _deterministic_tailor(
    job: JobRecord,
    profile: MasterProfile,
) -> tuple[dict[str, Any], list[SourceTraceEntry], list[TailoredAnswer]]:
    """Build an honest tailored resume plan and Q&A deterministically without an LLM."""
    populate_profile_item_ids(profile)
    job_text = " ".join(
        part for part in (job.title, job.company or "", job.description or "", job.ai_day_to_day or "") if part
    )
    job_keywords = _extract_keywords(job_text)

    trace: list[SourceTraceEntry] = []
    tailored_sections: dict[str, Any] = {}

    if profile.summary.strip():
        summary_text = profile.summary.strip()
        tailored_sections["summary"] = summary_text
        trace.append(
            SourceTraceEntry(
                section="summary",
                source_id="summary",
                original_text=summary_text,
                tailored_text=summary_text,
            )
        )

    ordered_skills = sorted(
        [s.strip() for s in profile.skills if s.strip()],
        key=lambda s: (-_keyword_score(s, job_keywords), profile.skills.index(s) if s in profile.skills else 0),
    )
    if ordered_skills:
        tailored_sections["skills"] = ordered_skills
        original_skills = ", ".join(s.strip() for s in profile.skills if s.strip())
        tailored_skills = ", ".join(ordered_skills)
        trace.append(
            SourceTraceEntry(
                section="skills",
                source_id="skills",
                original_text=original_skills,
                tailored_text=tailored_skills,
            )
        )

    ranked_experience = sorted(
        enumerate(profile.experience),
        key=lambda pair: (
            -_keyword_score(
                f"{pair[1].title} {pair[1].company} {' '.join(pair[1].highlights)}",
                job_keywords,
            ),
            pair[0],
        ),
    )
    exp_sections: list[dict[str, Any]] = []
    for _, exp in ranked_experience:
        clean_highlights = [h.strip() for h in exp.highlights if h.strip()]
        ordered_highlights = [
            h
            for _, h in sorted(
                enumerate(clean_highlights),
                key=lambda pair: (-_keyword_score(pair[1], job_keywords), pair[0]),
            )
        ]
        exp_sections.append({"source_id": exp.id, "highlights": ordered_highlights})
        if ordered_highlights:
            for bullet in ordered_highlights:
                trace.append(
                    SourceTraceEntry(
                        section="experience",
                        source_id=exp.id,
                        original_text=bullet,
                        tailored_text=bullet,
                    )
                )
        else:
            role_line = f"{exp.title} at {exp.company}".strip()
            trace.append(
                SourceTraceEntry(
                    section="experience",
                    source_id=exp.id,
                    original_text=role_line,
                    tailored_text=role_line,
                )
            )
    tailored_sections["experience"] = exp_sections

    ranked_projects = sorted(
        enumerate(profile.projects),
        key=lambda pair: (
            -_keyword_score(
                f"{pair[1].name} {pair[1].summary} {' '.join(pair[1].highlights)}",
                job_keywords,
            ),
            pair[0],
        ),
    )
    proj_sections: list[dict[str, Any]] = []
    for _, proj in ranked_projects:
        clean_highlights = [h.strip() for h in proj.highlights if h.strip()]
        ordered_highlights = [
            h
            for _, h in sorted(
                enumerate(clean_highlights),
                key=lambda pair: (-_keyword_score(pair[1], job_keywords), pair[0]),
            )
        ]
        proj_sections.append(
            {
                "source_id": proj.id,
                "summary": proj.summary.strip(),
                "highlights": ordered_highlights,
            }
        )
        if proj.summary.strip():
            trace.append(
                SourceTraceEntry(
                    section="projects",
                    source_id=proj.id,
                    original_text=proj.summary.strip(),
                    tailored_text=proj.summary.strip(),
                )
            )
        for bullet in ordered_highlights:
            trace.append(
                SourceTraceEntry(
                    section="projects",
                    source_id=proj.id,
                    original_text=bullet,
                    tailored_text=bullet,
                )
            )
    tailored_sections["projects"] = proj_sections

    edu_sections: list[dict[str, Any]] = []
    for edu in profile.education:
        clean_highlights = [h.strip() for h in edu.highlights if h.strip()]
        edu_sections.append({"source_id": edu.id, "highlights": clean_highlights})
        edu_text = f"{edu.degree} {edu.area} at {edu.institution}".strip()
        trace.append(
            SourceTraceEntry(
                section="education",
                source_id=edu.id,
                original_text=edu_text,
                tailored_text=edu_text,
            )
        )
    tailored_sections["education"] = edu_sections

    matching_skills = [s for s in ordered_skills if _keyword_score(s, job_keywords) > 0]
    highlighted_skills = matching_skills[:4] or ordered_skills[:4]
    skills_phrase = ", ".join(highlighted_skills)

    top_exp: ExperienceItem | None = ranked_experience[0][1] if ranked_experience else None
    exp_phrase = f"my prior work as {top_exp.title} at {top_exp.company}" if top_exp is not None else ""
    company_label = job.company or "your team"

    reasons = []
    if exp_phrase:
        reasons.append(f"aligns with {exp_phrase}")
    if skills_phrase:
        reasons.append(f"lets me apply {skills_phrase} in a focused setting")
    why = (
        f"I am interested in the {job.title} role at {company_label} because it {' and '.join(reasons)}."
        if reasons
        else ""
    )
    fit = ""
    if skills_phrase:
        grounding = f", grounded in {exp_phrase}" if exp_phrase else ""
        fit = f"My strongest relevant qualifications are {skills_phrase}{grounding}."
    elif exp_phrase:
        fit = f"My strongest relevant qualification is {exp_phrase}."

    answers = [
        TailoredAnswer(question="Why are you interested in this role?", answer=why),
        TailoredAnswer(
            question="What is your schedule and availability?",
            answer=profile.availability_notes.strip(),
        ),
        TailoredAnswer(question="Which skills or experiences make you a strong fit?", answer=fit),
    ]

    return tailored_sections, trace, answers


def _build_tailoring_prompts(job: JobRecord, profile: MasterProfile) -> tuple[str, str]:
    """Construct strict honesty-preserving prompts for LLM resume tailoring."""
    populate_profile_item_ids(profile)
    system_prompt = (
        "You are an honest career assistant tailoring a resume from a canonical MasterProfile. "
        "STRICT HONESTY RULES: "
        "1. NEVER fabricate jobs, companies, titles, skills, dates, degrees, or metrics. "
        "2. Only select, reorder, and concisely rephrase facts already in the MasterProfile. "
        "3. Every tailored bullet or statement MUST reference the exact source_id from the profile "
        "('summary', 'skills', or an exact exp-*, proj-*, edu-* id). "
        "4. Respect any user honesty_rules and availability_notes verbatim. "
        "Respond with a single JSON object containing exact keys: "
        "summary (string), skills (list of strings drawn only from MasterProfile.skills), "
        "experience (list of {source_id, highlights}), projects (list of {source_id, summary, highlights}), "
        "education (list of {source_id, highlights}), "
        "source_trace (list of {section, source_id, original_text, tailored_text}), "
        "answers (list of {question, answer})."
    )

    profile_payload = {
        "full_name": profile.full_name,
        "location": profile.location,
        "summary": profile.summary,
        "skills": profile.skills,
        "experience": [item.model_dump() for item in profile.experience],
        "projects": [item.model_dump() for item in profile.projects],
        "education": [item.model_dump() for item in profile.education],
        "availability_notes": profile.availability_notes,
        "honesty_rules": profile.honesty_rules,
    }

    user_prompt = (
        f"Target Job:\n"
        f"- Title: {job.title}\n"
        f"- Company: {job.company or 'Unknown'}\n"
        f"- Location: {job.location_raw or 'Unknown'}\n"
        f"- Description:\n{(job.description or 'No description provided.')[:3500]}\n\n"
        f"Canonical MasterProfile JSON:\n{json.dumps(profile_payload, indent=2)}"
    )
    return system_prompt, user_prompt


class AIResumeError(ValueError):
    """The AI answer cannot be trusted or used for a resume."""


def _require_words(payload: dict[str, Any]) -> None:
    """Refuse an AI reply that puts an object or list where resume words belong."""
    words = [payload.get("summary")]
    for section in ("experience", "projects", "education"):
        items = payload.get(section)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                highlights = item.get("highlights")
                words.append(item.get("summary"))
                words.extend(highlights if isinstance(highlights, list) else [])
    answers = payload.get("answers")
    for item in answers if isinstance(answers, list) else []:
        if isinstance(item, dict):
            words += [item.get("question"), item.get("answer")]
    if any(value is not None and not isinstance(value, str) for value in words):
        raise ValueError("The AI reply holds text that is not plain words.")


def _parse_llm_tailoring(
    payload: dict[str, Any],
    profile: MasterProfile,
) -> tuple[dict[str, Any], list[SourceTraceEntry], list[TailoredAnswer]]:
    """Parse and validate LLM tailoring JSON against MasterProfile honesty rules."""
    if not payload.keys() & {"summary", "skills", "experience", "projects", "education"}:
        raise ValueError("The AI reply holds no resume.")
    _require_words(payload)
    valid_skills_map = {s.strip().lower(): s.strip() for s in profile.skills if s.strip()}

    raw_skills = payload.get("skills")
    filtered_skills: list[str] = []
    if isinstance(raw_skills, list):
        for item in raw_skills:
            key = str(item).strip().lower()
            if key in valid_skills_map and valid_skills_map[key] not in filtered_skills:
                filtered_skills.append(valid_skills_map[key])
    if not filtered_skills:
        filtered_skills = [s.strip() for s in profile.skills if s.strip()]

    tailored_sections: dict[str, Any] = {
        "summary": str(payload.get("summary") or profile.summary).strip(),
        "skills": filtered_skills,
        "experience": payload.get("experience") if isinstance(payload.get("experience"), list) else [],
        "projects": payload.get("projects") if isinstance(payload.get("projects"), list) else [],
        "education": payload.get("education") if isinstance(payload.get("education"), list) else [],
    }

    raw_trace = payload.get("source_trace")
    trace: list[SourceTraceEntry] = []
    if isinstance(raw_trace, list):
        trace = [SourceTraceEntry.model_validate(item) for item in raw_trace if isinstance(item, dict)]

    # Ensure every referenced item in tailored_sections is also represented in trace validation.
    for section_name in ("experience", "projects", "education"):
        for item in tailored_sections[section_name]:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("source_id") or "").strip()
            if sid and not any(t.source_id == sid and t.section == section_name for t in trace):
                highlights = item.get("highlights")
                joined = "; ".join(str(h) for h in highlights) if isinstance(highlights, list) else ""
                trace.append(
                    SourceTraceEntry(
                        section=section_name,
                        source_id=sid,
                        original_text=joined,
                        tailored_text=joined,
                    )
                )

    validate_source_trace(profile, trace)

    raw_answers = payload.get("answers")
    answers: list[TailoredAnswer] = []
    if isinstance(raw_answers, list):
        for item in raw_answers:
            if isinstance(item, dict) and item.get("question") and item.get("answer"):
                answers.append(
                    TailoredAnswer(
                        question=str(item["question"]).strip(),
                        answer=str(item["answer"]).strip(),
                    )
                )

    return tailored_sections, trace, answers


def _row_to_resume_draft(row: sqlite3.Row) -> ResumeDraftResult:
    """Convert a resume_drafts database row into a ResumeDraftResult model."""
    trace_raw = json.loads(row["source_trace_json"] or "[]")
    answers_raw = json.loads(row["answers_json"] or "[]")
    return ResumeDraftResult(
        id=row["id"],
        job_id=row["job_id"],
        rendercv_yaml=row["rendercv_yaml"] or "",
        source_trace=[SourceTraceEntry.model_validate(item) for item in trace_raw],
        answers=[TailoredAnswer.model_validate(item) for item in answers_raw],
        pdf_path=row["pdf_path"],
        preview_png_path=row["preview_png_path"],
        approved_at=row["approved_at"],
        hand_edited=bool(row["hand_edited"]),
        created_at=row["created_at"],
    )


def get_latest_resume_draft(conn: sqlite3.Connection, job_id: int) -> ResumeDraftResult | None:
    """Fetch the most recent resume draft for a job, or None if none exists."""
    row = conn.execute(
        "SELECT * FROM resume_drafts WHERE job_id = ? ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return _row_to_resume_draft(row) if row is not None else None


def current_resume_pdf(draft: ResumeDraftResult | None, data_dir: Path) -> Path | None:
    """Return the PDF to show and attach: the upload if there is one, else the built resume."""
    if draft is None or not draft.pdf_path:
        return None
    pdf = Path(draft.pdf_path)
    uploaded = data_dir / "uploaded_resume.pdf"
    if not uploaded.is_file():
        return pdf if draft.rendercv_yaml else None
    if draft.rendercv_yaml:
        pdf = pdf.with_name(f"job-{draft.job_id}-upload.pdf")
    shutil.copyfile(uploaded, pdf)
    return pdf


def approve_resume_draft(conn: sqlite3.Connection, draft_id: int) -> ResumeDraftResult:
    """Stamp approved_at on a resume draft and return the updated record."""
    now = _utc_now()
    with conn:
        cursor = conn.execute(
            "UPDATE resume_drafts SET approved_at = ? WHERE id = ?",
            (now, draft_id),
        )
    if cursor.rowcount == 0:
        raise ValueError(f"Resume draft {draft_id} not found")
    row = conn.execute("SELECT * FROM resume_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"Failed to read resume draft {draft_id}")
    return _row_to_resume_draft(row)


def save_edited_resume_draft(
    conn: sqlite3.Connection,
    job_id: int,
    rendercv_yaml: str,
    output_dir: Path,
) -> ResumeDraftResult:
    """Compile hand-edited RenderCV YAML and store it as the job's newest draft."""
    previous = get_latest_resume_draft(conn, job_id)
    if previous is None:
        raise ValueError(f"Job {job_id} has no resume draft to edit")

    try:
        document = yaml.safe_load(rendercv_yaml)
    except yaml.YAMLError as exc:
        raise RuntimeError(str(exc)) from exc

    temp_slug = f"job-{job_id}-edit"
    final_pdf = output_dir / f"job-{job_id}.pdf"
    final_png: Path | None = None
    try:
        tmp_pdf, tmp_png = compile_rendercv_pdf(
            rendercv_yaml=rendercv_yaml,
            output_dir=output_dir,
            slug=temp_slug,
        )
        cv = document.get("cv") if isinstance(document, dict) else None
        sections = cv.get("sections") if isinstance(cv, dict) else None
        if not isinstance(sections, dict) or not any(sections.values()):
            raise ValueError("The text has no resume sections under cv. Nothing changed.")
        tmp_pdf.replace(final_pdf)

        if tmp_png is not None and tmp_png.exists():
            final_png = output_dir / f"job-{job_id}.png"
            tmp_png.replace(final_png)

        tmp_yaml = output_dir / f"{temp_slug}.yaml"
        if tmp_yaml.exists():
            tmp_yaml.replace(output_dir / f"job-{job_id}.yaml")
    finally:
        for leftover in output_dir.glob(f"{temp_slug}*"):
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)

    with conn:
        cursor = conn.execute(
            """
            INSERT INTO resume_drafts (
                job_id, rendercv_yaml, source_trace_json, answers_json,
                pdf_path, preview_png_path, approved_at, created_at, hand_edited
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 1)
            """,
            (
                job_id,
                rendercv_yaml,
                json.dumps([entry.model_dump() for entry in previous.source_trace]),
                json.dumps([ans.model_dump() for ans in previous.answers]),
                str(final_pdf),
                str(final_png) if final_png is not None else None,
                _utc_now(),
            ),
        )
    row = conn.execute("SELECT * FROM resume_drafts WHERE id = ?", (cursor.lastrowid,)).fetchone()
    if row is None:
        raise RuntimeError("Failed to read inserted resume_drafts row")
    return _row_to_resume_draft(row)


def update_resume_draft_answers(
    conn: sqlite3.Connection,
    job_id: int,
    answers: list[TailoredAnswer],
) -> ResumeDraftResult:
    """Update tailored Q&A answers on the latest resume draft for a job."""
    latest = get_latest_resume_draft(conn, job_id)
    if latest is None or latest.id is None:
        raise ValueError(f"Job {job_id} has no resume draft to update")
    with conn:
        conn.execute(
            "UPDATE resume_drafts SET answers_json = ? WHERE id = ?",
            (json.dumps([ans.model_dump() for ans in answers]), latest.id),
        )
    row = conn.execute("SELECT * FROM resume_drafts WHERE id = ?", (latest.id,)).fetchone()
    if row is None:
        raise RuntimeError(f"Failed to read resume draft {latest.id}")
    return _row_to_resume_draft(row)


def generate_resume_draft(
    conn: sqlite3.Connection,
    job_id: int,
    llm_client: LLMClient,
    output_dir: Path,
    use_ai: bool = True,
) -> ResumeDraftResult:
    """Generate, validate, compile, and persist an honest tailored resume draft for a job."""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found")

    profile = get_master_profile(conn)
    populate_profile_item_ids(profile)

    master_resume_path = output_dir.parent / "master_resume.yaml"
    uploaded_path = output_dir.parent / "uploaded_resume.pdf"
    uploaded = uploaded_path.is_file()
    if uploaded or master_resume_path.is_file():
        _, trace, answers = _deterministic_tailor(job, profile)
        rendercv_yaml = "" if uploaded else master_resume_path.read_text(encoding="utf-8")
        yaml_hash = hashlib.sha256(rendercv_yaml.encode("utf-8")).hexdigest()[:16]
        output_dir.mkdir(parents=True, exist_ok=True)
        cached_pdf = output_dir / f"master-{yaml_hash}.pdf"
        cached_png = output_dir / f"master-{yaml_hash}.png"
        if uploaded:
            cached_pdf = uploaded_path
            cached_png = output_dir / "no-preview.png"
        if not cached_pdf.is_file():
            compiled_pdf, compiled_png = compile_rendercv_pdf(
                rendercv_yaml=rendercv_yaml,
                output_dir=output_dir,
                slug=f"master-{yaml_hash}",
            )
            compiled_pdf.replace(cached_pdf)
            if compiled_png is not None and compiled_png.exists():
                compiled_png.replace(cached_png)
        pdf_path = output_dir / f"job-{job_id}.pdf"
        shutil.copy2(cached_pdf, pdf_path)
        preview_png_path: Path | None = None
        if cached_png.is_file():
            preview_png_path = output_dir / f"job-{job_id}.png"
            shutil.copy2(cached_png, preview_png_path)
    else:
        content = (profile.summary.strip(), profile.experience, profile.projects, profile.education, profile.skills)
        if not profile.full_name.strip() or not any(content):
            raise ValueError("Fill in your name and work history in Master profile, or upload a resume PDF.")
        payload = None
        if use_ai and llm_client.is_configured:
            try:
                payload = llm_client.complete_json(*_build_tailoring_prompts(job, profile))
            except LLMError as exc:
                llm_client.last_error = str(exc)
        if payload is None:
            tailored_sections, trace, answers = _deterministic_tailor(job, profile)
        else:
            try:
                tailored_sections, trace, answers = _parse_llm_tailoring(payload, profile)
            except (TypeError, ValueError) as exc:
                raise AIResumeError(str(exc)) from exc

        validate_source_trace(profile, trace)
        rendercv_yaml = build_rendercv_yaml(profile, tailored_sections)
        pdf_path, preview_png_path = compile_rendercv_pdf(
            rendercv_yaml=rendercv_yaml,
            output_dir=output_dir,
            slug=f"job-{job_id}",
        )

    now = _utc_now()
    with conn:
        cursor = conn.execute(
            """
            INSERT INTO resume_drafts (
                job_id, rendercv_yaml, source_trace_json, answers_json,
                pdf_path, preview_png_path, approved_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                job_id,
                rendercv_yaml,
                json.dumps([entry.model_dump() for entry in trace]),
                json.dumps([ans.model_dump() for ans in answers]),
                str(pdf_path),
                str(preview_png_path) if preview_png_path is not None else None,
                now,
            ),
        )
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND status NOT IN (?, ?, ?)",
            (
                str(JobStatus.READY_TO_SUBMIT),
                now,
                job_id,
                str(JobStatus.APPLIED),
                str(JobStatus.INTERVIEWING),
                str(JobStatus.OFFER),
            ),
        )

    draft_id = cursor.lastrowid
    row = conn.execute("SELECT * FROM resume_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        raise RuntimeError("Failed to read inserted resume_drafts row")
    return _row_to_resume_draft(row)
