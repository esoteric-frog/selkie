"""Behavior tests for the seventh safety tester report: AI replies with objects where words belong."""

from __future__ import annotations

from typing import Any

import pytest

from selkie.models import ExperienceItem, MasterProfile, ProjectItem
from selkie.services.resume import _parse_llm_tailoring

_OBJECT = {"text": "Filed records"}


@pytest.mark.parametrize(
    "reply",
    [
        {"summary": _OBJECT},
        {"experience": [{"source_id": "e1", "highlights": [_OBJECT]}]},
        {"projects": [{"source_id": "p1", "summary": _OBJECT}]},
        {"experience": [], "answers": [{"question": "Why us?", "answer": _OBJECT}]},
    ],
)
def test_reply_with_an_object_for_words_is_refused(reply: dict[str, Any]) -> None:
    profile = MasterProfile(
        full_name="Jane",
        experience=[ExperienceItem(id="e1", company="Acme", title="Clerk")],
        projects=[ProjectItem(id="p1", name="Archive")],
    )
    with pytest.raises(ValueError, match="not plain words"):
        _parse_llm_tailoring(reply, profile)
