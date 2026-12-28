from pathlib import Path

import pytest

from selkie.models import MasterProfile
from selkie.services.applier import AssistedApplyResult, run_assisted_fill

_PROFILE = MasterProfile(
    full_name="Jane Marie Doe", email="jane@x.com", phone="(555) 123-4567", location="Austin, TX 78701"
)
_BOXES = '<label>Name<input name="a"></label><label>Email<input name="b"></label><label>Phone<input name="c"></label>'


def _fill(tmp_path: Path, body: str) -> AssistedApplyResult:
    page = tmp_path / "form.html"
    page.write_text(f"<!doctype html><form>{body}</form>", encoding="utf-8")
    result = run_assisted_fill(
        page.as_uri(), _PROFILE, None, answers=[{"question": "Why this job?", "answer": "Because."}], headless=True
    )
    assert result.status == "paused_for_review", result.message
    return result


@pytest.mark.parametrize(
    "body",
    [
        f"<fieldset><legend>Reference 1</legend>{_BOXES}</fieldset>",
        f"<h3>Emergency contact</h3><div>{_BOXES}</div>",
        f'<div role="group" aria-label="References">{_BOXES}</div>',
        f'<div role="group" aria-labelledby="t"><span id="t">Emergency contact</span>{_BOXES}</div>',
        '<h2>References</h2><label>Why should we call them?<textarea name="n"></textarea></label>',
    ],
)
def test_boxes_in_another_persons_group_stay_empty(tmp_path: Path, body: str) -> None:
    assert _fill(tmp_path, body).filled_fields == []


@pytest.mark.parametrize(
    "body",
    [
        f"<fieldset><legend>Reference 1</legend></fieldset>{_BOXES}",
        f"<h3>Emergency contact</h3><h3>Your details</h3>{_BOXES}",
        f"<h1>Manager at Acme Company</h1>{_BOXES}",
        f"<fieldset><h3>References</h3></fieldset>{_BOXES}",
    ],
)
def test_my_boxes_near_another_group_still_fill(tmp_path: Path, body: str) -> None:
    assert len(_fill(tmp_path, body).filled_fields) == 3


@pytest.mark.parametrize(
    "label",
    ["Type your full name to sign", "Sign here with your full name", "Type your name to e-sign", "Signed (full name)"],
)
def test_the_robot_never_signs(tmp_path: Path, label: str) -> None:
    assert _fill(tmp_path, f'<label>{label}<input name="f"></label>').filled_fields == []


@pytest.mark.parametrize(
    "label", ["Desired location", "Store location", "Preferred work location", "Job location", "Location preference"]
)
def test_job_place_boxes_stay_empty(tmp_path: Path, label: str) -> None:
    assert _fill(tmp_path, f'<label>{label}<input name="f"></label>').filled_fields == []


@pytest.mark.parametrize("label", ["Location", "Current location", "Your city"])
def test_home_place_boxes_still_fill(tmp_path: Path, label: str) -> None:
    assert len(_fill(tmp_path, f'<label>{label}<input name="f"></label>').filled_fields) == 1
