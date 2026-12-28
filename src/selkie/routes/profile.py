"""Master profile routes: view/edit canonical facts, experience, projects, and education."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse

from selkie.db import get_master_profile, update_master_profile
from selkie.models import EducationItem, ExperienceItem, ProjectItem
from selkie.routes.deps import (
    get_db,
    get_settings_from_request,
    redirect_with_notice,
    render_page,
)
from selkie.services.resume import normalize_email

router = APIRouter()


def _parse_lines(raw_text: str) -> list[str]:
    """Split multi-line text into stripped non-empty lines."""
    return [line.strip() for line in raw_text.splitlines() if line.strip()]


def _put_item(items: list[Any], new_item: Any, item_id: str) -> bool:
    """Append new_item, or replace the item with item_id in place. Return False if item_id is unknown."""
    if not item_id:
        items.append(new_item)
        return True
    for idx, existing in enumerate(items):
        if existing.id == item_id:
            new_item.id = item_id
            items[idx] = new_item
            return True
    return False


@router.get("/profile")
def view_profile(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the editable Master Profile screen."""
    profile = get_master_profile(conn)
    return render_page(
        request=request,
        conn=conn,
        template_name="profile.html",
        active_nav="profile",
        context={
            "profile": profile,
            "has_resume_pdf": (
                get_settings_from_request(request).data_dir / "uploaded_resume.pdf"
            ).is_file(),
        },
    )


@router.post("/profile")
def save_profile_core(
    full_name: str = Form(default=""),
    email: str = Form(default=""),
    phone: str = Form(default=""),
    location: str = Form(default=""),
    summary: str = Form(default=""),
    skills: str = Form(default=""),
    availability_notes: str = Form(default=""),
    honesty_rules: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Update scalar fields and skill list on the canonical MasterProfile."""
    profile = get_master_profile(conn)
    profile.full_name = full_name.strip()
    profile.email = email.strip()
    profile.phone = phone.strip()
    profile.location = location.strip()
    profile.summary = summary.strip()
    # A comma inside brackets belongs to the skill: "Excel (pivot tables, macros)".
    profile.skills = [item.strip() for item in re.findall(r"(?:\([^()]*\)|[^,])+", skills) if item.strip()]
    profile.availability_notes = availability_notes.strip()
    profile.honesty_rules = honesty_rules.strip()
    update_master_profile(conn, profile)
    if profile.email and normalize_email(profile.email) is None:
        return redirect_with_notice(
            "/profile",
            notice=f"Saved, but the email address {profile.email} is not correct. Your resume will not show it.",
            notice_type="warn",
        )
    return redirect_with_notice("/profile", notice="Saved master profile.", notice_type="pass")


@router.post("/profile/experience")
def add_profile_experience(
    item_id: str = Form(default=""),
    company: str = Form(...),
    title: str = Form(...),
    location: str = Form(default=""),
    start_date: str = Form(default=""),
    end_date: str = Form(default=""),
    highlights: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Append or edit an ExperienceItem on MasterProfile."""
    profile = get_master_profile(conn)
    if not company.strip() or not title.strip():
        return redirect_with_notice("/profile", notice="A company name and job title is necessary.", notice_type="error")
    new_item = ExperienceItem(
        company=company.strip(),
        title=title.strip(),
        location=location.strip(),
        start_date=start_date.strip(),
        end_date=end_date.strip(),
        highlights=_parse_lines(highlights),
    )
    if not _put_item(profile.experience, new_item, item_id.strip()):
        return redirect_with_notice(
            "/profile", notice="Item not found. Nothing changed.", notice_type="error"
        )
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Saved experience entry.", notice_type="pass")


@router.post("/profile/experience/{item_id}/delete")
def delete_profile_experience(
    item_id: str,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Remove an ExperienceItem by its canonical source ID."""
    profile = get_master_profile(conn)
    profile.experience = [item for item in profile.experience if item.id != item_id]
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Removed experience entry.", notice_type="warn")


@router.post("/profile/projects")
def add_profile_project(
    item_id: str = Form(default=""),
    name: str = Form(...),
    url: str = Form(default=""),
    summary: str = Form(default=""),
    highlights: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Append or edit a ProjectItem on MasterProfile."""
    profile = get_master_profile(conn)
    if not name.strip():
        return redirect_with_notice("/profile", notice="A project name is necessary.", notice_type="error")
    new_item = ProjectItem(
        name=name.strip(),
        url=url.strip(),
        summary=summary.strip(),
        highlights=_parse_lines(highlights),
    )
    if not _put_item(profile.projects, new_item, item_id.strip()):
        return redirect_with_notice(
            "/profile", notice="Item not found. Nothing changed.", notice_type="error"
        )
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Saved project entry.", notice_type="pass")


@router.post("/profile/projects/{item_id}/delete")
def delete_profile_project(
    item_id: str,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Remove a ProjectItem by its canonical source ID."""
    profile = get_master_profile(conn)
    profile.projects = [item for item in profile.projects if item.id != item_id]
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Removed project entry.", notice_type="warn")


@router.post("/profile/education")
def add_profile_education(
    item_id: str = Form(default=""),
    institution: str = Form(...),
    degree: str = Form(default=""),
    area: str = Form(default=""),
    start_date: str = Form(default=""),
    end_date: str = Form(default=""),
    highlights: str = Form(default=""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Append or edit an EducationItem on MasterProfile."""
    profile = get_master_profile(conn)
    if not institution.strip():
        return redirect_with_notice("/profile", notice="An institution name is necessary.", notice_type="error")
    new_item = EducationItem(
        institution=institution.strip(),
        degree=degree.strip(),
        area=area.strip(),
        start_date=start_date.strip(),
        end_date=end_date.strip(),
        highlights=_parse_lines(highlights),
    )
    if not _put_item(profile.education, new_item, item_id.strip()):
        return redirect_with_notice(
            "/profile", notice="Item not found. Nothing changed.", notice_type="error"
        )
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Saved education entry.", notice_type="pass")


@router.post("/profile/education/{item_id}/delete")
def delete_profile_education(
    item_id: str,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Remove an EducationItem by its canonical source ID."""
    profile = get_master_profile(conn)
    profile.education = [item for item in profile.education if item.id != item_id]
    update_master_profile(conn, profile)
    return redirect_with_notice("/profile", notice="Removed education entry.", notice_type="warn")


_MAX_RESUME_BYTES = 10 * 1024 * 1024


def save_uploaded_resume(upload: UploadFile, data_dir: Path) -> str | None:
    """Store a user's resume PDF. Return an error message, or None on success."""
    content = upload.file.read(_MAX_RESUME_BYTES + 1)
    if len(content) > _MAX_RESUME_BYTES:
        return "That file is over 10 MB."
    is_pdf = (
        content.startswith(b"%PDF-")
        and b"%%EOF" in content[-1024:]
        and re.search(rb"\d+\s+\d+\s+obj\b", content)
    )
    if not is_pdf:
        return "That file is not a PDF."
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "uploaded_resume.pdf").write_bytes(content)
    return None


@router.post("/profile/resume-pdf")
def upload_resume_pdf(request: Request, resume: UploadFile = File(...)) -> RedirectResponse:
    """Accept the user's own resume PDF."""
    error = save_uploaded_resume(resume, get_settings_from_request(request).data_dir)
    if error:
        return redirect_with_notice("/profile", notice=error, notice_type="error")
    return redirect_with_notice("/profile", notice="Saved your resume PDF.")


@router.post("/profile/resume-pdf/delete")
def delete_resume_pdf(request: Request) -> RedirectResponse:
    """Remove the uploaded resume PDF."""
    (get_settings_from_request(request).data_dir / "uploaded_resume.pdf").unlink(missing_ok=True)
    return redirect_with_notice("/profile", notice="Removed your resume PDF.", notice_type="warn")
