"""Settings & map routes: user preferences, geocoding, weights, and avoid zones."""

from __future__ import annotations

import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, get_args
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from selkie.config import (
    UNREADABLE_ENV,
    LLMProvider,
    Settings,
    env_files,
    is_readable_env,
)
from selkie.db import (
    add_avoid_zone,
    delete_avoid_zone,
    get_user_preferences,
    list_avoid_zones,
    list_jobs,
    update_job_status,
    update_user_preferences,
)
from selkie.llm.client import (
    LLMClient,
    LLMError,
    api_base,
    cli_signed_in,
    detect_available_cli_providers,
    start_cli_login,
)
from selkie.models import AvoidZone, JobStatus, ScoreWeights, UserPreferences
from selkie.routes.deps import (
    FormNumber,
    FormWholeNumber,
    OptionalFormNumber,
    OptionalFormWholeNumber,
    get_db,
    get_settings_from_request,
    redirect_with_notice,
    render_page,
)
from selkie.services.filters import blocked_word_reasons
from selkie.services.geo import MAX_ADDRESS_LENGTH, geocode_address

router = APIRouter()

_API_KEY_FIELDS = {
    "anthropic": "anthropic_api_key",
    "openai": "openai_api_key",
    "gemini": "gemini_api_key",
    "openai_compatible": "custom_api_key",
}

_ALLOWED_LLM_PROVIDERS = get_args(LLMProvider)


def _resolve_env_path(settings: Settings) -> Path:
    """The .env file that Selkie saves to."""
    return env_files(settings.data_dir)[-1]


def _one_line(value: str) -> str:
    """Remove every character that counts as a line break."""
    return "".join(value.splitlines()).strip()


def _read_env_lines(env_path: Path) -> list[str]:
    if not env_path.exists():
        return []
    text = env_path.read_text(encoding="utf-8-sig").removesuffix("\n")
    return text.split("\n") if text else []


def _unreadable_env_redirect(settings: Settings) -> RedirectResponse | None:
    """Refuse to change anything when a .env file cannot be read."""
    if not all(map(is_readable_env, env_files(settings.data_dir))):
        return redirect_with_notice(
            "/settings", notice=f"Nothing changed. {UNREADABLE_ENV}", notice_type="error"
        )
    return None


def _env_value(value: str) -> str:
    """Quote and escape a value when the .env reader would otherwise change it."""
    value = value.replace("${", "${:-$}{")  # reads back as a literal "${"
    if not re.search(r"""[\s#'"\\]""", value):
        return value
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _persist_env_values(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append key=value pairs in a .env file while preserving other keys."""
    sanitized = {
        key: _env_value(_one_line(value))
        for key, value in updates.items()
    }
    existing_lines = _read_env_lines(env_path)
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = re.sub(r"^export\s+", "", line.split("=", 1)[0].strip()).strip("'").upper()
            if key in sanitized:
                new_lines.append(f"{key}={sanitized[key]}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, value in sanitized.items():
        if key not in seen:
            new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _save_env(paths: list[Path], updates: dict[str, str]) -> RedirectResponse | None:
    """Write the updates to every file, or refuse when one of them is locked."""
    try:
        for path in paths:
            path.touch(mode=0o600, exist_ok=True)
            path.chmod(0o600)
        for path in paths:
            _persist_env_values(path, updates)
    except OSError:
        return _refuse(
            "Nothing changed. Selkie could not save the .env file. Make sure the file is not locked."
        )
    return None


def _set_by_terminal(updates: dict[str, str]) -> list[str]:
    """Names the terminal sets to something else. The terminal beats .env at restart."""
    exported = {name.upper(): value.strip() for name, value in os.environ.items()}
    return [name for name, value in updates.items() if exported.get(name) not in (None, "", value)]


def _parse_coordinates(lat: str, lng: str) -> tuple[float | None, float | None]:
    """Parse optional latitude and longitude. Raise ValueError for no such place."""
    parsed: list[float | None] = []
    for raw, limit in ((lat, 90.0), (lng, 180.0)):
        value = float(raw) if raw.strip() else None
        if value is not None and not (math.isfinite(value) and abs(value) <= limit):
            raise ValueError(raw)
        parsed.append(value)
    return parsed[0], parsed[1]


def _refuse(notice: str) -> RedirectResponse:
    return redirect_with_notice("/settings", notice=notice, notice_type="error")


_BAD_COORDINATES = "Latitude must be -90 to 90. Longitude must be -180 to 180."


def _split_terms(raw: str) -> list[str]:
    """Split comma- or newline-separated terms into stripped non-empty strings."""
    return [part.strip() for part in re.split(r"[,\n]+", raw) if part.strip()]


@router.get("/settings")
def view_settings(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Render the Settings & Avoid Zones map page."""
    return _settings_page(request, conn, get_user_preferences(conn))


def _settings_page(
    request: Request, conn: sqlite3.Connection, prefs: UserPreferences, **flash: Any
) -> Any:
    """Render Settings with these preferences in the boxes, saved or not."""
    avoid_zones = list_avoid_zones(conn)
    settings = get_settings_from_request(request)
    cli_providers = detect_available_cli_providers()
    zone_map_data = {
        "home_lat": prefs.home_lat,
        "home_lng": prefs.home_lng,
        "home_address": prefs.home_address,
        "avoid_zones": [zone.model_dump() for zone in avoid_zones],
    }
    return render_page(
        request=request,
        conn=conn,
        template_name="settings.html",
        active_nav="settings",
        context={
            "prefs": prefs,
            "avoid_zones": avoid_zones,
            "zone_map_data": zone_map_data,
            "ai_provider": settings.llm_provider,
            "ai_model": settings.llm_model or "",
            "ai_base_url": settings.llm_base_url or "",
            "ai_key_saved": bool(getattr(settings, _API_KEY_FIELDS.get(settings.llm_provider, ""), None)),
            "any_key_saved": any(getattr(settings, field) for field in _API_KEY_FIELDS.values()),
            "ai_signed_in": cli_signed_in(settings.llm_provider),
            "cli_providers": cli_providers,
            **flash,
        },
    )


@router.post("/settings/ai")
def save_ai_provider(
    request: Request,
    llm_provider: str = Form(...),
    llm_model: str = Form(default=""),
    api_key: str = Form(default=""),
    llm_base_url: str = Form(default=""),
) -> RedirectResponse:
    """Update the active AI provider and model override in memory and .env."""
    provider = llm_provider.strip()
    if provider not in _ALLOWED_LLM_PROVIDERS:
        return redirect_with_notice(
            "/settings",
            notice=f"Unsupported AI provider: {provider}.",
            notice_type="error",
        )

    settings = get_settings_from_request(request)
    if refusal := _unreadable_env_redirect(settings):
        return refusal
    env_path = _resolve_env_path(settings)

    cleaned_model = _one_line(llm_model)
    model_cleared = False
    # "Other" has no default model, so the name in the form is always meant.
    if provider not in (settings.llm_provider, "openai_compatible") and cleaned_model == (settings.llm_model or ""):
        model_cleared = bool(cleaned_model)
        cleaned_model = ""  # the form still held the old provider's model

    base_url = _one_line(llm_base_url).rstrip("/")
    if provider == "openai_compatible":
        try:
            if any(char.isspace() for char in base_url):
                raise ValueError("space in web address")
            parsed = urlparse(base_url)
            parsed.port  # raises ValueError for a port that is not a number
        except ValueError:
            return _refuse("The web address is not correct. Check it and save again.")
        is_local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        problem = None
        if not parsed.hostname or not (parsed.scheme == "https" or (parsed.scheme == "http" and is_local)):
            problem = "The web address must start with https:// (http:// only for this computer)."
        elif not cleaned_model:
            problem = 'The model name is missing. "Other" needs one.'
        if problem:
            return redirect_with_notice("/settings", notice=problem, notice_type="error")

    updates = {"LLM_PROVIDER": provider, "LLM_MODEL": cleaned_model}
    key_removed = False
    if provider == "openai_compatible":
        if api_base(base_url) != api_base(settings.llm_base_url) and not api_key.strip():
            # A saved key belongs to one server. Never send it to a new one.
            key_removed = bool(settings.custom_api_key)
            updates["CUSTOM_API_KEY"] = ""
        updates["LLM_BASE_URL"] = base_url

    key_field = _API_KEY_FIELDS.get(provider)
    new_key = _one_line(api_key)
    if key_field and new_key:
        updates[key_field.upper()] = new_key

    if refusal := _save_env([env_path], updates):
        return refusal
    for name, value in updates.items():
        setattr(settings, name.lower(), value or None)
    settings.llm_provider_problem = None
    request.app.state.auto_tried = set()
    notice, notice_type = f"Saved AI provider ({provider}).", "pass"
    if new_key and not key_field:
        notice += " The key was not saved, because this choice does not use a key."
        notice_type = "warn"
    if key_field and provider != "openai_compatible" and not (getattr(settings, key_field) or "").strip():
        notice += " The API key is missing. Type it and save again."
        notice_type = "warn"
    if model_cleared:
        notice += " The model name was cleared, because it belonged to the old choice. Type it again if you want it."
        notice_type = "warn"
    if key_removed:
        notice += " Old key removed, because the web address changed. Type the new key."
        notice_type = "warn"
    if from_terminal := _set_by_terminal(updates):
        notice += (
            f" But your terminal sets {', '.join(from_terminal)}."
            " Remove it there, or it replaces this choice when Selkie restarts."
        )
        notice_type = "warn"
    return redirect_with_notice("/settings", notice=notice, notice_type=notice_type)


@router.post("/settings/ai/forget-keys")
def forget_ai_keys(request: Request) -> RedirectResponse:
    """Remove every saved AI key from memory and .env."""
    settings = get_settings_from_request(request)
    if refusal := _unreadable_env_redirect(settings):
        return refusal
    env_path = _resolve_env_path(settings)
    names = [field.upper() for field in _API_KEY_FIELDS.values()]
    paths = [p for p in env_files(settings.data_dir) if p == env_path or p.exists()]
    if refusal := _save_env(paths, dict.fromkeys(names, "")):
        return refusal
    for field in _API_KEY_FIELDS.values():
        setattr(settings, field, None)
    notice = "Removed saved API keys."
    if from_terminal := _set_by_terminal(dict.fromkeys(names, "")):
        notice += (
            f" But your terminal still sets {', '.join(from_terminal)}."
            " Remove it there too, or it comes back when Selkie restarts."
        )
    return redirect_with_notice("/settings", notice=notice, notice_type="warn")


@router.post("/settings/ai/login")
def login_ai_account(request: Request) -> RedirectResponse:
    """Start the ChatGPT or Claude browser sign-in for the selected provider."""
    provider = get_settings_from_request(request).llm_provider
    try:
        started = start_cli_login(provider)
    except OSError:
        return redirect_with_notice(
            "/settings",
            notice="The app for this account did not start. Install it again.",
            notice_type="error",
        )
    if started is None:
        return redirect_with_notice(
            "/settings", notice="Install the app for this account first.", notice_type="error"
        )
    if not started:
        return redirect_with_notice(
            "/settings", notice="The sign-in did not start. Try again.", notice_type="error"
        )
    return redirect_with_notice(
        "/settings", notice="Finish the sign-in in your browser, then reload this page."
    )


@router.post("/settings/ai/test")
def test_ai_connection(request: Request) -> RedirectResponse:
    """Send one tiny request so the user knows the AI connection works."""
    request.app.state.auto_tried = set()
    client = LLMClient(get_settings_from_request(request))
    if client.settings.llm_provider == "agy_cli" and not client.is_configured:
        return redirect_with_notice("/settings", notice="Install Antigravity.", notice_type="error")
    if not client.is_configured:
        return redirect_with_notice(
            "/settings", notice="AI is off or not fully set up.", notice_type="error"
        )
    try:
        client.complete_json("Reply with JSON only.", 'Reply with {"ok": true}')
    except LLMError as exc:
        return redirect_with_notice(
            "/settings", notice=f"AI test failed: {str(exc)[:200]}", notice_type="error"
        )
    return redirect_with_notice("/settings", notice="AI connection works.")


def add_blocked_titles(conn: sqlite3.Connection, raw: str) -> int:
    """Save new blocked title words and reject queued jobs that now match them."""
    prefs = get_user_preferences(conn)
    known = {word.lower() for word in prefs.title_dealbreakers}
    for word in _split_terms(raw):
        if word.lower() not in known:
            known.add(word.lower())
            prefs.title_dealbreakers.append(word)
    update_user_preferences(conn, prefs)
    return _reject_blocked_jobs(conn, prefs)


def _reject_blocked_jobs(conn: sqlite3.Connection, prefs: UserPreferences) -> int:
    """Reject queued jobs that match a blocked word or dealbreaker."""
    removed = 0
    for job in list_jobs(conn, status=JobStatus.QUEUED):
        if job.id is not None and blocked_word_reasons(job, prefs):
            update_job_status(conn, job.id, JobStatus.REJECTED)
            removed += 1
    return removed


@router.post("/settings/blocked-titles")
def block_title_words(
    words: str = Form(default=""),
    next_url: str = Form(default="/settings"),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Add words that reject a job by its title."""
    removed = add_blocked_titles(conn, words)
    target = next_url if next_url == "/" or next_url.startswith("/?") else "/settings"
    return redirect_with_notice(target, notice=f"Saved. Removed {removed} queued job(s).")


@router.post("/settings/blocked-titles/remove")
def unblock_title_word(
    word: str = Form(...),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Remove one blocked title word."""
    prefs = get_user_preferences(conn)
    prefs.title_dealbreakers = [item for item in prefs.title_dealbreakers if item != word]
    update_user_preferences(conn, prefs)
    return redirect_with_notice("/settings", notice=f"Removed '{word}'.", notice_type="warn")


@router.post("/settings/preferences")
def save_preferences(
    request: Request,
    home_address: str = Form(default=""),
    home_lat: str = Form(default=""),
    home_lng: str = Form(default=""),
    min_drive_minutes: OptionalFormWholeNumber = None,
    max_drive_minutes: OptionalFormWholeNumber = None,
    min_hourly_pay: OptionalFormNumber = None,
    full_time_min_hourly_pay: OptionalFormNumber = None,
    min_hours_per_week: OptionalFormNumber = None,
    max_hours_per_week: OptionalFormNumber = None,
    min_monthly_take_home: OptionalFormNumber = None,
    effective_tax_rate: OptionalFormNumber = None,
    search_terms: str = Form(default=""),
    dealbreakers: str = Form(default=""),
    weight_take_home_pay: OptionalFormNumber = None,
    weight_enjoyability: OptionalFormNumber = None,
    weight_travel_distance: OptionalFormNumber = None,
    weight_privacy_odds: OptionalFormNumber = None,
    weight_networking: OptionalFormNumber = None,
    rank_pay_weight: OptionalFormNumber = None,
    rank_enjoy_weight: OptionalFormNumber = None,
    rank_commute_weight: OptionalFormNumber = None,
    action: str = Form(default="save"),
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    """Persist updated UserPreferences and ScoreWeights, geocoding home address if needed."""
    cleaned_address = home_address.strip()
    if len(cleaned_address) > MAX_ADDRESS_LENGTH:
        return _refuse("Not saved. That address is too long.")
    try:
        parsed_lat, parsed_lng = _parse_coordinates(home_lat, home_lng)
    except ValueError:
        return _refuse(f"Not saved. {_BAD_COORDINATES}")

    stored = get_user_preferences(conn)
    if cleaned_address != stored.home_address and (parsed_lat, parsed_lng) == (
        stored.home_lat,
        stored.home_lng,
    ):
        parsed_lat = parsed_lng = None

    geocode_notice = ""
    if cleaned_address and (action == "geocode" or parsed_lat is None or parsed_lng is None):
        geocoded = geocode_address(conn, cleaned_address)
        if geocoded is not None:
            parsed_lat, parsed_lng, _ = geocoded
            geocode_notice = " Home address geocoded."
        else:
            geocode_notice = " Could not geocode home address; saved remaining settings."

    def keep(new: Any, old: Any) -> Any:
        return old if new is None else new

    weights = stored.score_weights
    updated = UserPreferences(
        id=1,
        title_dealbreakers=stored.title_dealbreakers,
        home_address=cleaned_address,
        home_lat=parsed_lat,
        home_lng=parsed_lng,
        min_drive_minutes=keep(min_drive_minutes, stored.min_drive_minutes),
        max_drive_minutes=keep(max_drive_minutes, stored.max_drive_minutes),
        min_hourly_pay=keep(min_hourly_pay, stored.min_hourly_pay),
        full_time_min_hourly_pay=keep(full_time_min_hourly_pay, stored.full_time_min_hourly_pay),
        min_hours_per_week=keep(min_hours_per_week, stored.min_hours_per_week),
        max_hours_per_week=keep(max_hours_per_week, stored.max_hours_per_week),
        min_monthly_take_home=keep(min_monthly_take_home, stored.min_monthly_take_home),
        effective_tax_rate=keep(effective_tax_rate, stored.effective_tax_rate),
        dealbreakers=_split_terms(dealbreakers),
        search_terms=_split_terms(search_terms),
        score_weights=ScoreWeights(
            take_home_pay=keep(weight_take_home_pay, weights.take_home_pay),
            enjoyability=keep(weight_enjoyability, weights.enjoyability),
            travel_distance=keep(weight_travel_distance, weights.travel_distance),
            privacy_odds=keep(weight_privacy_odds, weights.privacy_odds),
            networking=keep(weight_networking, weights.networking),
        ),
        rank_pay_weight=max(0.0, keep(rank_pay_weight, stored.rank_pay_weight)),
        rank_enjoy_weight=max(0.0, keep(rank_enjoy_weight, stored.rank_enjoy_weight)),
        rank_commute_weight=max(0.0, keep(rank_commute_weight, stored.rank_commute_weight)),
    )
    for low, high, label in (
        (updated.min_drive_minutes, updated.max_drive_minutes, "drive time"),
        (updated.min_hours_per_week, updated.max_hours_per_week, "weekly hours"),
    ):
        if low > high:
            return _settings_page(
                request,
                conn,
                updated,
                notice=f"Not saved. Minimum {label} cannot be more than maximum {label}.",
                notice_type="error",
                unsaved=True,
            )
    update_user_preferences(conn, updated)
    removed = _reject_blocked_jobs(conn, updated)
    removed_notice = f" Removed {removed} queued job(s)." if removed else ""
    return redirect_with_notice(
        "/settings",
        notice=f"Saved preferences.{removed_notice}{geocode_notice}",
        notice_type="pass",
    )


@router.post("/settings/avoid-zones")
def create_avoid_zone(
    name: str = Form(...),
    address: str = Form(default=""),
    lat: str = Form(default=""),
    lng: str = Form(default=""),
    radius_miles: FormNumber = 3.0,
    radius_minutes: FormWholeNumber = 8,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Create a new AvoidZone from map coordinates or geocoded address."""
    if not name.strip():
        return redirect_with_notice(
            "/settings", notice="An avoid zone name is necessary.", notice_type="error"
        )
    cleaned_address = address.strip()
    if len(cleaned_address) > MAX_ADDRESS_LENGTH:
        return _refuse("Not added. That address is too long.")
    try:
        parsed_lat, parsed_lng = _parse_coordinates(lat, lng)
    except ValueError:
        return _refuse(f"Not added. {_BAD_COORDINATES}")

    if (parsed_lat is None or parsed_lng is None) and cleaned_address:
        geocoded = geocode_address(conn, cleaned_address)
        if geocoded is not None:
            parsed_lat, parsed_lng, _ = geocoded

    if parsed_lat is None or parsed_lng is None:
        return redirect_with_notice(
            "/settings",
            notice="Click the map or provide an address that can be geocoded to add an avoid zone.",
            notice_type="error",
        )

    zone = add_avoid_zone(
        conn,
        AvoidZone(
            name=name.strip(),
            address=cleaned_address,
            lat=parsed_lat,
            lng=parsed_lng,
            radius_miles=radius_miles,
            radius_minutes=radius_minutes,
        ),
    )
    return redirect_with_notice(
        "/settings",
        notice=f"Added avoid zone '{zone.name}' ({zone.radius_miles:.1f} mi).",
        notice_type="pass",
    )


@router.post("/settings/avoid-zones/{zone_id}/delete")
def remove_avoid_zone(
    zone_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    """Delete an AvoidZone by ID."""
    deleted = delete_avoid_zone(conn, zone_id)
    notice = "Deleted avoid zone." if deleted else "Avoid zone was already removed."
    return redirect_with_notice("/settings", notice=notice, notice_type="warn")
