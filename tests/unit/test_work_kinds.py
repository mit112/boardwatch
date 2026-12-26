"""The kinds of work a title names (T538). Titles are real ones, sorted by hand."""

from __future__ import annotations

import pytest

from boardwatch.rank.role_taxonomy import parse_role_taxonomy
from boardwatch.rank.work_kinds import kinds_named, work_kinds

SOFTWARE = parse_role_taxonomy({"version": 1, "field": "software", "bundled": True})


@pytest.mark.parametrize(("title", "kinds"), [
    ("Software Engineer", []),
    ("Associate Software Engineer", []),
    ("Software Engineer, Full Stack and Cloud", ["Full stack", "Cloud and operations"]),
    ("Front-End Web Developer", ["Front end"]),
    (".NET Developer", ["Back end"]),
    ("ASP.NET Developer", ["Back end"]),
    ("Software Engineer, Amazon Web Services", []),
    ("Software Engineer 1 - Web Applications", ["Front end"]),
    ("Software Engineer 2 (C, C++)", ["Systems"]),
    ("Backend Software Engineer Graduate (Machine Moderation Platform)", ["Back end"]),
    ("Digital Android Software Engineer", ["Mobile"]),
    ("AI Engineer", ["AI"]),
    ("Associate Data Engineer (December 2026 Grads)", ["Data"]),
    ("QA SDET", ["Testing"]),
    ("Forward Deployed AI Engineer", ["AI", "Customer-facing"]),
    # Whole words only: "Maintenance" holds "ai", "Capital" holds "api", "Iosif" holds "ios".
    ("Maintenance Developer, Capital Iosif", []),
    ("Software Integration Engineer", []),
])
def test_what_a_software_title_names(title: str, kinds: list[str]) -> None:
    assert kinds_named(title, work_kinds(SOFTWARE)) == kinds


def test_a_user_with_role_families_of_their_own_gets_those() -> None:
    nursing = parse_role_taxonomy({
        "version": 1, "field": "nursing",
        "role_families": [
            {"id": "intensive-care", "title_words": ["icu", "critical care"]},
            {"id": "pediatrics", "title_words": ["pediatric"]},
        ],
    })
    assert kinds_named("Pediatric ICU Nurse, Web", work_kinds(nursing)) == [
        "Intensive care", "Pediatrics",
    ]


def test_no_taxonomy_names_no_kind() -> None:
    assert work_kinds(None) == ()
