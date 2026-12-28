"""Playwright-assisted job application form filler with strict human-in-the-loop stop."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import (
    Error as PlaywrightError,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)
from pydantic import BaseModel, Field

from selkie.models import MasterProfile

_WORD_RE = re.compile(r"[a-z0-9]+")

_CAPTCHA_SELECTORS = (
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="turnstile"]',
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "#cf-turnstile",
    "[data-sitekey]",
    'input[name="g-recaptcha-response"]',
    'input[name="h-captcha-response"]',
    'input[name="cf-turnstile-response"]',
)

_OTHER_PERSON_PREFIXES = (
    "referen", "referr", "referee", "emergency", "supervisor", "manager", "school", "college",
    "universit", "institution", "employer", "company", "recruiter", "spouse", "parent",
    "guardian", "relative", "friend", "previous", "partner", "landlord", "boss", "nextofkin",
)

# Titles of a form section that asks about someone who is not the applicant.
_OTHER_PERSON_SECTION_RE = re.compile(
    r"\b(?:references?|referees?|emergency contacts?|next of kin|supervisor|spouse|guardian|parent|relative|landlord"
    r"|(?:previous|former|current) (?:employer|manager))\b"
)

_LEGAL_RE = re.compile(
    r"authori[sz]|legally|felony|convict|criminal|visa\b|sponsor|citizen|eligib|background check"
    r"|disabilit|veteran|gender|\brace\b|ethnic|at least 18"
)

_QUESTION_TOPICS = (
    {"why"},
    {"availability", "schedule", "hours"},
    {"skill", "skills", "experience", "fit"},
)

_OTHER_NAME_WORDS = frozenset(
    "middle preferred pronounce pronunciation nick nickname maiden former pet pets dog cat "
    "mother father child business account project team degree major course certificate certification "
    "event venue product".split()
)

# The only words that may sit before "name" (or after "name of") when the box asks for the applicant.
_MY_NAME_QUALIFIERS = frozenset(
    "full legal complete whole personal your my applicant candidate contact print printed enter type "
    "provide the systemfield".split()
)
_NAME_QUALIFIER_RE = re.compile(r"\bname of (?:(?:the|your|a) )?([a-z]+)|([a-z]+)(?:'s)?[\s_-]+name\b")

_NOT_MY_NAME_RE = re.compile(
    r"signature|signing|\bsigned\b|\be-?sign\b|\bsign\b(?![ -]?(?:up|in)\b)|organi[sz]ation|website|hear about|(?:position|job|role)[ _-]?(?:name|title)\b"
    r"|name of (?:the |your )?(?:job|position|role)"
)

_PHONE_PART_RE = re.compile(r"extension|\bext\b|country|area[ _-]?code|dial|\btype\b|phone[ _-]?type")

_ONE_TIME_CODE_RE = re.compile(r"\b(?:verification|security|confirmation|one[ -]?time)[ _-]?(?:code|pin)\b|\botp\b|passcode")

_OFF_TOPIC_RE = re.compile(
    r"\b(?:leave|leaving|left|quit|fired|terminated|sleep|salary|wages?|conflict|gaps?)\b"
    r"|\b(?:last|previous|former) (?:employer|job|company|position)\b"
    r"|\bwhy\b.*\byour (?:\w+ )?(?:major|degree)\b|\bfield of study\b"
)

# A box about work that only mentions a phone or email, e.g. "Email marketing experience".
_ABOUT_WORK_RE = re.compile(
    r"\byears?\b|\bexperience\b|\b(?:e-?mail|mobile|phone)[ _-]+(?:marketing|campaign|develop|apps?\b|engineer|platform|design|support)"
)

_CALL_TIME_RE = re.compile(r"\bwhen\b|\b(?:best|preferred|good) (?:time|day)|\btimes? to (?:call|phone|reach|contact)")

_NAME_PARTICLES = frozenset("van von de der den del della da di du la le st".split())
_NAME_SUFFIXES = frozenset("jr sr ii iii iv phd md".split())

_FILLER_WORDS = frozenset(
    "a an and are at be been do for have how i in is it of on or our the this to us we what will "
    "with work you your role job position".split()
)

_RESUME_BOX_RE = re.compile(r"resume|r\u00e9sum\u00e9|curriculum|\bcv\b|(?:upload|attach|your)[_-]?cv|cv[_-]?(?:file|upload)")

# A file box that says only these words asks for no particular document.
_PLAIN_FILE_WORDS = frozenset(
    "file files upload attachment attachments attach document your a an the here choose select drop browse".split()
)

_GATE_TEXT_MARKERS = (
    "verify you are human",
    "i am not a robot",
    "i'm not a robot",
    "complete the captcha",
    "security check to continue",
    "please sign in to apply",
    "log in to continue",
)


class AssistedApplyResult(BaseModel):
    """Outcome of an assisted form fill run that always stops before final submission."""

    status: str
    url: str
    filled_fields: list[str] = Field(default_factory=list)
    uploaded_resume: bool = False
    message: str


def _detect_captcha_or_login(page: Page) -> str | None:
    """Return a reason string if a CAPTCHA or login wall is detected, else None."""
    for selector in _CAPTCHA_SELECTORS:
        shown = page.locator(selector).evaluate_all(
            """(nodes) => nodes.some((node) => node.checkVisibility({ visibilityProperty: true })
                && !node.closest('[data-size="invisible"]')
                && !/[?&]size=invisible/.test(node.getAttribute("src") || ""))"""
        )
        if shown:
            return f"CAPTCHA widget detected ({selector})."

    password_inputs = page.locator('input[type="password"]')
    for idx in range(password_inputs.count()):
        if password_inputs.nth(idx).is_visible():
            return "Login or account password field detected."

    try:
        body_text = page.locator("body").inner_text(timeout=2000).lower()
    except Exception:
        body_text = ""

    for marker in _GATE_TEXT_MARKERS:
        if marker in body_text:
            return f"Human verification or login prompt detected ('{marker}')."

    return None


def _extract_descriptor(el: Locator) -> tuple[str, str, str, str]:
    """Return (tag_name, input_type, field_label, lowercase_descriptor) for a form control."""
    meta: dict[str, str] = el.evaluate(
        """(node) => {
            const parts = [];
            if (node.id) {
                const lbl = document.querySelector(`label[for="${CSS.escape(node.id)}"]`);
                if (lbl) parts.push(lbl.innerText || lbl.textContent || "");
            }
            const parentLabel = node.closest("label");
            if (parentLabel) parts.push(parentLabel.innerText || parentLabel.textContent || "");
            return {
                tag: (node.tagName || "").toLowerCase(),
                type: (node.getAttribute("type") || "").toLowerCase(),
                name: node.getAttribute("name") || "",
                id: node.getAttribute("id") || "",
                placeholder: node.getAttribute("placeholder") || "",
                ariaLabel: node.getAttribute("aria-label") || "",
                autocomplete: node.getAttribute("autocomplete") || "",
                labelText: parts.join(" "),
            };
        }"""
    )
    tag = meta["tag"]
    input_type = meta["type"] or ("text" if tag == "input" else tag)
    field_label = (
        meta["name"]
        or meta["id"]
        or meta["ariaLabel"]
        or meta["placeholder"]
        or meta["labelText"].strip()
        or tag
    )
    descriptor = " | ".join(
        part
        for part in (
            meta["name"],
            meta["id"],
            meta["placeholder"],
            meta["ariaLabel"],
            meta["autocomplete"],
            meta["labelText"],
        )
        if part
    ).lower()
    return tag, input_type, field_label, descriptor


def _in_other_persons_section(el: Locator) -> bool:
    """Read the group titles around a box; the page title (h1) is the job, not a section."""
    titles: list[str] = el.evaluate(
        """(node) => {
            const titles = [];
            for (let p = node.parentElement; p; p = p.parentElement) {
                if (p.tagName === "FIELDSET")
                    titles.push(p.querySelector(":scope > legend")?.textContent);
                if (p.matches("[role=group], [role=radiogroup], section")) {
                    titles.push(p.getAttribute("aria-label"));
                    for (const id of (p.getAttribute("aria-labelledby") || "").split(/\\s+/))
                        titles.push(document.getElementById(id)?.textContent);
                }
            }
            const heading = [...node.getRootNode().querySelectorAll("h2,h3,h4,h5,h6,[role=heading]")]
                .filter((h) => h.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)
                .filter((h) => !h.closest("fieldset") || h.closest("fieldset").contains(node))
                .pop();
            titles.push(heading?.textContent);
            return titles.filter(Boolean);
        }"""
    )
    return any(_OTHER_PERSON_SECTION_RE.search(title.lower()) for title in titles)


def _paint_shows(el: Locator) -> bool:
    """Recolor the box and compare screenshots, so anything painted over it counts."""
    style = el.get_attribute("style")
    shots = []
    for color in ("#000", "#fff"):
        el.evaluate(
            """(node, color) => [["background", color], ["box-shadow", "none"], ["transition", "none"]]
                .forEach(([name, value]) => node.style.setProperty(name, value, "important"))""",
            color,
        )
        shots.append(el.screenshot(animations="disabled"))
    el.evaluate(
        """(node, style) => style === null
            ? node.removeAttribute("style") : node.setAttribute("style", style)""",
        style,
    )
    return shots[0] != shots[1]


def _user_can_see(el: Locator) -> bool:
    """Reject boxes that are transparent, masked, tiny, off the page, clipped away, covered
    or that would show typed text in the color of the page behind it."""
    looks_visible = bool(
        el.evaluate(
            """(node) => {
                if (!node.checkVisibility({ opacityProperty: true, visibilityProperty: true }))
                    return false;
                const inside = (box, outer) => {
                    const x = box.left + box.width / 2, y = box.top + box.height / 2;
                    return x >= outer.left && x <= outer.right && y >= outer.top && y <= outer.bottom;
                };
                const paint = document.createElement("canvas")
                    .getContext("2d", { willReadFrequently: true });
                paint.fillStyle = "#fff";
                paint.fillRect(0, 0, 1, 1);
                const backdrop = [];
                let pictured = false;
                for (let p = node; p; p = p.parentElement || p.getRootNode().host) {
                    const style = getComputedStyle(p);
                    if (/opacity\\(0%?\\)/.test(style.filter) || style.maskImage !== "none")
                        return false;
                    pictured ||= style.backgroundImage !== "none";
                    backdrop.unshift(style.backgroundColor);
                }
                const pixel = (color) => {
                    paint.fillStyle = color;
                    paint.fillRect(0, 0, 1, 1);
                    return paint.getImageData(0, 0, 1, 1).data;
                };
                backdrop.forEach(pixel);
                const behind = paint.getImageData(0, 0, 1, 1).data;
                const typed = pixel(getComputedStyle(node).webkitTextFillColor);
                if (!pictured && behind.every((v, i) => Math.abs(v - typed[i]) < 16))
                    return false;
                const own = node.getBoundingClientRect();
                for (let p = node.parentElement; p && p !== document.body; p = p.parentElement) {
                    const style = getComputedStyle(p);
                    if (/hidden|clip/.test(style.overflow) && !inside(own, p.getBoundingClientRect()))
                        return false;
                }
                node.scrollIntoView({ block: "center", inline: "nearest" });
                const box = node.getBoundingClientRect();
                const left = box.left + window.scrollX;
                if (box.width < 10 || box.height < 10
                    || left + box.width <= 0 || left >= document.documentElement.clientWidth
                    || box.bottom + window.scrollY <= 0)
                    return false;
                const root = node.getRootNode();
                const at = [box.left + box.width / 2, box.top + box.height / 2];
                const paints = (top) => {
                    if (top.closest("img,svg,canvas,video")) return true;
                    for (let p = top; p && !p.contains(node); p = p.parentElement) {
                        for (const part of [null, "::before", "::after"]) {
                            const style = getComputedStyle(p, part);
                            if (part && style.content === "none") continue;
                            paint.clearRect(0, 0, 1, 1);
                            if (style.backgroundImage !== "none" || pixel(style.backgroundColor)[3] > 230)
                                return true;
                        }
                    }
                    return false;
                };
                const hit = root.elementFromPoint(...at);
                if (hit !== node
                    && (![...(node.labels || [])].some((label) => label.contains(hit)) || paints(hit)))
                    return false;
                // A cover with pointer-events:none still hides the box, so hit-test it too.
                const sheet = new CSSStyleSheet();
                sheet.replaceSync("*, ::before, ::after { pointer-events: auto !important }");
                const adopted = root.adoptedStyleSheets;
                root.adoptedStyleSheets = [...adopted, sheet];
                const forced = [...root.querySelectorAll("*")]
                    .filter((el) => getComputedStyle(el).pointerEvents === "none")
                    .map((el) => [el, el.getAttribute("style")]);
                forced.forEach(([el]) => el.style.setProperty("pointer-events", "auto", "important"));
                const top = root.elementFromPoint(...at);
                const covered = top !== node && !top.contains(node) && paints(top);
                forced.forEach(([el, style]) =>
                    style === null ? el.removeAttribute("style") : el.setAttribute("style", style));
                root.adoptedStyleSheets = adopted;
                return !covered;
            }"""
        )
    )
    return looks_visible and _paint_shows(el)


# "State" as a verb, and questions that only mention a place.
_STATE_VERB_RE = re.compile(r"\bplease (?:state|specify)\b|\bstate (?=your|the|if|whether|why|how|any)")
_NOT_A_PLACE_RE = re.compile(
    r"\b(?:willing|relocat\w*|salary|pay|rate|hear|birth|born)\b|\byes\s*/\s*no\b"
    r"|\b(?:desired|preferred|store|job|office|work|branch|target)[ _-]+(?:work[ _-]+)?(?:location|city|state)\b"
    r"|\blocation[ _-]+(?:preference|of interest)"
    r"|^(?!.*\b(?:where|what|which)\b).*\b(?:are|do|will|would|can|have) you\b"
)


def _split_name(full_name: str) -> tuple[str, str]:
    """Split a full name into (first_name, last_name)."""
    parts = [part for part in full_name.strip().split() if part]
    if not parts:
        return "", ""
    while len(parts) > 2 and parts[-1].lower().replace(".", "").strip(",") in _NAME_SUFFIXES:
        parts.pop()
    if len(parts) == 1:
        return parts[0], ""
    start = next((i for i in range(1, len(parts)) if parts[i].lower() in _NAME_PARTICLES), len(parts) - 1)
    return parts[0], " ".join(parts[start:]).rstrip(",")


def resume_file_name(full_name: str) -> str:
    """Return the file name an employer sees, e.g. Jane-Doe-Resume.pdf."""
    return "-".join([*re.findall(r"\w+", full_name), "Resume"]) + ".pdf"


def _match_text_input_value(
    input_type: str,
    descriptor: str,
    profile: MasterProfile,
) -> str | None:
    """Heuristically map an <input> descriptor to the corresponding MasterProfile value."""
    tokens = set(_WORD_RE.findall(descriptor))
    first_name, last_name = _split_name(profile.full_name)

    if _ONE_TIME_CODE_RE.search(descriptor):
        return None

    if _LEGAL_RE.search(descriptor) or "kin" in tokens or any(t.startswith(_OTHER_PERSON_PREFIXES) for t in tokens):
        return None

    if input_type not in ("email", "tel") and _ABOUT_WORK_RE.search(descriptor):
        return None

    if input_type == "email" or "email" in tokens or "e-mail" in descriptor:
        return profile.email.strip() or None

    if input_type == "tel" or tokens & {"phone", "mobile", "telephone", "tel"}:
        if _PHONE_PART_RE.search(descriptor) or _CALL_TIME_RE.search(descriptor):
            return None
        return profile.phone.strip() or None

    if "name" in descriptor and (tokens & _OTHER_NAME_WORDS or _NOT_MY_NAME_RE.search(descriptor)):
        return None

    if re.search(r"\bfirst(?: name)? ?(?:and|&|\+|/) ?last\b", descriptor):
        return profile.full_name.strip() or None

    if any(
        phrase in descriptor
        for phrase in ("first_name", "firstname", "first name", "fname", "given-name", "given name")
    ):
        return first_name or None

    if any(
        phrase in descriptor
        for phrase in (
            "last_name",
            "lastname",
            "last name",
            "lname",
            "family-name",
            "family name",
            "surname",
        )
    ):
        return last_name or None

    if any((after or before) not in _MY_NAME_QUALIFIERS for after, before in _NAME_QUALIFIER_RE.findall(descriptor)):
        return None

    if any(
        phrase in descriptor
        for phrase in ("full_name", "fullname", "full name", "your name", "applicant name", "candidate name")
    ) or ("name" in tokens and not (tokens & {"company", "user", "username", "file", "first", "last"})):
        return profile.full_name.strip() or None

    if _NOT_A_PLACE_RE.search(descriptor):
        return None
    tokens = set(_WORD_RE.findall(_STATE_VERB_RE.sub("", descriptor)))
    return _match_place_value(tokens, profile.location.strip()) or None


def _match_place_value(tokens: set[str], location: str) -> str:
    """Return the part of a "City, ST" location that an address box asks for."""
    city, _, rest = location.partition(",")
    state = re.sub(r"[\d-]+", "", rest).strip()
    if tokens & {"zip", "zipcode", "postal", "postcode", "street"}:
        return ""
    if tokens & {"location", "residence"} or {"city", "state"} <= tokens:
        return location
    if tokens & {"city", "town", "level2"}:
        return city.strip()
    if tokens & {"state", "province", "level1"}:
        return state
    return ""


def _normalize_answers(answers: list[dict[str, Any]] | None) -> list[tuple[str, str]]:
    """Normalize tailored Q&A dictionaries into (question, answer) tuples."""
    if not answers:
        return []
    pairs: list[tuple[str, str]] = []
    for item in answers:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if answer:
            pairs.append((question, answer))
    return pairs


def _match_textarea_answer(
    descriptor: str,
    qa_pairs: list[tuple[str, str]],
    used_indices: set[int],
    textarea_count: int,
) -> tuple[int, str] | None:
    """Pick the best matching tailored answer for a <textarea> based on keyword overlap."""
    if not qa_pairs:
        return None
    if _OFF_TOPIC_RE.search(descriptor):
        return None
    desc_tokens = set(_WORD_RE.findall(descriptor))
    best_idx: int | None = None
    best_score = 0

    for idx, (question, _) in enumerate(qa_pairs):
        if idx in used_indices:
            continue
        q_tokens = set(_WORD_RE.findall(question.lower()))
        score = len((desc_tokens & q_tokens) - _FILLER_WORDS)
        if score < 2:
            score = 0
        score += 2 * sum(bool(desc_tokens & topic and q_tokens & topic) for topic in _QUESTION_TOPICS)
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_idx is not None and best_score > 0:
        return best_idx, qa_pairs[best_idx][1]

    first_is_hours = bool(set(_WORD_RE.findall(qa_pairs[0][0].lower())) & _QUESTION_TOPICS[1])
    if textarea_count == 1 and 0 not in used_indices and not first_is_hours and (
        desc_tokens & {"cover", "note", "notes", "about", "additional", "message", "summary", "answer"}
    ):
        return 0, qa_pairs[0][1]

    return None


def _try_fill(el: Locator, value: str) -> bool:
    """Fill one box; a box that refuses the value, such as a number box, is left for the user."""
    try:
        el.fill(value)
    except PlaywrightError:
        return False
    return True


def _hold_window(page: Page, keep_open_seconds: float | None) -> None:
    """Keep the page open for review until the user closes it or the time runs out."""
    if keep_open_seconds == 0:
        return
    timeout_ms = 0 if keep_open_seconds is None else int(keep_open_seconds * 1000)
    try:
        page.wait_for_event("close", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass


def run_assisted_fill(
    url: str,
    profile: MasterProfile,
    resume_pdf_path: Path | None,
    answers: list[dict[str, Any]] | None = None,
    headless: bool = False,
    keep_open_seconds: float | None = 0.0,
    on_filled: Callable[[AssistedApplyResult], None] | None = None,
) -> AssistedApplyResult:
    """Open an application page, fill known fields and resume, and stop before submit."""
    filled_fields: list[str] = []
    uploaded_resume = False
    qa_pairs = _normalize_answers(answers)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)

                gate_reason = _detect_captcha_or_login(page)
                if gate_reason is not None:
                    gate_result = AssistedApplyResult(
                        status="captcha_or_login_detected",
                        url=url,
                        filled_fields=[],
                        uploaded_resume=False,
                        message=gate_reason,
                    )
                    if on_filled is not None:
                        on_filled(gate_result)
                    _hold_window(page, keep_open_seconds)
                    return gate_result

                text_inputs = page.locator(
                    'input:not([type="hidden"]):not([type="submit"]):not([type="button"])'
                    ':not([type="reset"]):not([type="checkbox"]):not([type="radio"])'
                    ':not([type="file"]):not([type="password"])'
                )
                for idx in range(text_inputs.count()):
                    el = text_inputs.nth(idx)
                    if not _user_can_see(el) or not el.is_editable() or _in_other_persons_section(el):
                        continue
                    _, input_type, field_label, descriptor = _extract_descriptor(el)
                    value = _match_text_input_value(input_type, descriptor, profile)
                    if value and _try_fill(el, value):
                        filled_fields.append(field_label)

                if resume_pdf_path is not None and resume_pdf_path.exists():
                    file_inputs = page.locator('input[type="file"]')
                    file_candidates: list[tuple[int, Locator, str, str]] = []
                    for idx in range(file_inputs.count()):
                        el = file_inputs.nth(idx)
                        if not el.is_enabled():
                            continue
                        _, _, field_label, descriptor = _extract_descriptor(el)
                        words = set(_WORD_RE.findall(descriptor))
                        priority = 0 if _RESUME_BOX_RE.search(descriptor) else 1
                        if priority and words - _PLAIN_FILE_WORDS:
                            continue
                        file_candidates.append((priority, el, field_label, descriptor))
                    if file_candidates:
                        file_candidates.sort(key=lambda item: item[0])
                        _, target_file_input, file_label, _ = file_candidates[0]
                        target_file_input.set_input_files(
                            {
                                "name": resume_file_name(profile.full_name),
                                "mimeType": "application/pdf",
                                "buffer": resume_pdf_path.read_bytes(),
                            }
                        )
                        uploaded_resume = True
                        filled_fields.append(file_label)

                textareas = page.locator("textarea")
                visible_textareas: list[tuple[Locator, str, str]] = []
                for idx in range(textareas.count()):
                    el = textareas.nth(idx)
                    if not _user_can_see(el) or not el.is_editable() or _in_other_persons_section(el):
                        continue
                    _, _, field_label, descriptor = _extract_descriptor(el)
                    if _LEGAL_RE.search(descriptor):
                        continue
                    visible_textareas.append((el, field_label, descriptor))

                used_answer_indices: set[int] = set()
                for el, field_label, descriptor in visible_textareas:
                    matched = _match_textarea_answer(
                        descriptor=descriptor,
                        qa_pairs=qa_pairs,
                        used_indices=used_answer_indices,
                        textarea_count=len(visible_textareas),
                    )
                    if matched is not None and _try_fill(el, matched[1]):
                        used_answer_indices.add(matched[0])
                        filled_fields.append(field_label)

                result = AssistedApplyResult(
                    status="paused_for_review",
                    url=url,
                    filled_fields=filled_fields,
                    uploaded_resume=uploaded_resume,
                    message=(
                        f"Filled {len(filled_fields)} field(s). Stopped before submit for human review."
                    ),
                )
                if on_filled is not None:
                    on_filled(result)
                _hold_window(page, keep_open_seconds)
                return result
            finally:
                browser.close()
    except Exception as exc:
        err_result = AssistedApplyResult(
            status="error",
            url=url,
            filled_fields=filled_fields,
            uploaded_resume=uploaded_resume,
            message=str(exc),
        )
        if on_filled is not None:
            on_filled(err_result)
        return err_result
