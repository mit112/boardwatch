"""Byte pins and review deadlines for the live captures that sit inline in test files.

Two captures have no fixture directory and no `tools/generalization/fixtures.py` entry:
the Greenhouse form questions copied verbatim from a live payload on 2026-09-17, and the
LinkedIn page captures of 2026-09-26. Nothing reds if one of those strings is tidied — a
curly quote straightened, a double space collapsed — so each is pinned here by a digest over
its values, the way `test_the_vendor_catalog_is_pinned` pins the JSON-LD catalog, and each
carries a review deadline the way the lane shapes do.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import cast

_UNIT = Path(__file__).parent
_FORM_QUESTIONS = _UNIT / "test_form_questions.py"
_LINKEDIN_SLICE = _UNIT / "test_jobapps_linkedin_slice.py"

# sha256 over the canonical JSON of the named constants in each file, as the tests below
# recompute it. Literals, never recomputations of the expectation: an assertion that
# recomputes the thing it is checking passes against any capture at all.
_FORM_DIGEST = "a968d766e4e4bf0a130c95451287daa22cd1330703bc1feddd931a8dd14958a7"
_LINKEDIN_DIGEST = "1911c21f73ad32c1e6feb859c30684b2a3b3df696970fb7d4179731c205ec242"

_FORM_NAMES = ("TENET3", "RELATIVITY", "GIFTOGRAM", "EEO_VEVRAA", "EEO_CITIZENSHIP_CLAUSE")
_FORM_DATE = "FORM_QUESTIONS_CAPTURED"
_FORM_REVIEW = "FORM_QUESTIONS_REVIEW_BY"
_LINKEDIN_NAMES = (
    "_CONSENT",
    "PAY_AND_POSTER_JD",
    "PAY_AND_POSTER_PAGE",
    "AI_UPSELL_JD",
    "AI_UPSELL_PAGE",
    "PLAIN_JD",
    "PLAIN_PAGE",
)
_LINKEDIN_DATE = "LINKEDIN_CAPTURED"
_LINKEDIN_REVIEW = "LINKEDIN_SLICE_REVIEW_BY"


def _capture_values(module: ModuleType, names: tuple[str, ...]) -> dict[str, object]:
    values: dict[str, object] = {}
    for name in names:
        value = getattr(module, name)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            value = dataclasses.asdict(value)
        values[name] = value
    return values


def _digest(values: dict[str, object]) -> str:
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _module_level_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def test_the_greenhouse_form_questions_are_pinned() -> None:
    import test_form_questions

    module = cast(ModuleType, test_form_questions)
    actual = _digest(_capture_values(module, _FORM_NAMES))
    assert actual == _FORM_DIGEST, (
        "a captured form-question string changed. The captures are verbatim from the live "
        "Greenhouse payloads of 2026-09-17 — restore the exact bytes (curly quotes, the "
        "'U. S.' spacing, the double space before ~3) or, if the live payload really moved, "
        "re-copy it and re-pin _FORM_DIGEST in tests/unit/test_inline_capture_pins.py"
    )


def test_the_linkedin_page_captures_are_pinned() -> None:
    import test_jobapps_linkedin_slice

    module = cast(ModuleType, test_jobapps_linkedin_slice)
    actual = _digest(_capture_values(module, _LINKEDIN_NAMES))
    assert actual == _LINKEDIN_DIGEST, (
        "a captured LinkedIn page string changed. The captures are from job-apps' tree on "
        "2026-09-26 — restore the exact bytes or, if the live page really moved, re-copy it "
        "and re-pin _LINKEDIN_DIGEST in tests/unit/test_inline_capture_pins.py"
    )


def test_no_unlisted_capture_constant_in_either_file() -> None:
    form_missing = _module_level_names(_FORM_QUESTIONS) - set(_FORM_NAMES) - {
        _FORM_DATE,
        _FORM_REVIEW,
    }
    assert form_missing == set(), (
        f"new module-level constant(s) {sorted(form_missing)} in test_form_questions.py. "
        "If it is a live capture, list it in _FORM_NAMES here and re-pin _FORM_DIGEST; "
        "otherwise this file is not the place for it"
    )
    linkedin_missing = _module_level_names(_LINKEDIN_SLICE) - set(_LINKEDIN_NAMES) - {
        _LINKEDIN_DATE,
        _LINKEDIN_REVIEW,
        "PAGES",
        "_RULE",
    }
    assert linkedin_missing == set(), (
        f"new module-level constant(s) {sorted(linkedin_missing)} in "
        "test_jobapps_linkedin_slice.py. If it is a live capture, list it in _LINKEDIN_NAMES "
        "here and re-pin _LINKEDIN_DIGEST; otherwise this file is not the place for it"
    )


def test_each_capture_is_still_in_review() -> None:
    import test_form_questions
    import test_jobapps_linkedin_slice

    form_review = cast(date, test_form_questions.FORM_QUESTIONS_REVIEW_BY)
    assert date.today() <= form_review, (
        f"the Greenhouse form-question captures were due for review before {form_review} and "
        "have NOT been re-checked live since 2026-09-17. Re-fetch the three boards' "
        "questions payloads (tenet3/8810809002, relativity/8726261002, "
        "giftogram/4392576009), confirm the strings still match, then roll "
        "FORM_QUESTIONS_REVIEW_BY in tests/unit/test_form_questions.py forward with the "
        "date and reason recorded beside it"
    )
    linkedin_review = cast(date, test_jobapps_linkedin_slice.LINKEDIN_SLICE_REVIEW_BY)
    assert date.today() <= linkedin_review, (
        f"the LinkedIn page captures were due for review before {linkedin_review} and have "
        "NOT been re-checked live since 2026-09-26. Re-capture a page of each of the three "
        "shapes (pay range and poster card, the AI upsell with its three sign-in forms, and "
        "neither) from job-apps' tree, confirm the strings still match, then roll "
        "LINKEDIN_SLICE_REVIEW_BY in tests/unit/test_jobapps_linkedin_slice.py forward with "
        "the date and reason recorded beside it"
    )
