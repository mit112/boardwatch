"""A whitespace-only line is an empty line to heading governance, in BOTH directions (T413, breaker swarm round 2).

Before a heading's list it must not cut the reach (Apple's "Preferred Qualifications  \\n\\n  \\n..."); after a blank line that
ended the reach it must not revive it. The second direction was a false clear: a binding paragraph bar read as preferred.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Facts, Policy

FAMILIES = ("work_auth", "experience_years", "clearance", "degree", "student_status", "contract_not_fte", "internship")
FACTS = Facts.model_validate({"highest_degree": "bachelor", "field_of_study": "computer_science", "total_years_experience": 2})
POLICY = Policy(families=dict.fromkeys(FAMILIES, "blocker"))


@pytest.fixture(scope="module")
def catalog():  # type: ignore[no-untyped-def]
    return load_rules(Path(tempfile.mkdtemp()))


@pytest.mark.parametrize(
    "body",
    [
        "Nice to have:\nGo experience\n\n  \nWe require 8 years of experience.",
        "Nice to have:\nGo experience\n\n\t\nWe require 8 years of experience.",
        "Preferred Qualifications\nEducation\nGo experience\n\n  \nWe require 8 years of experience.",
        "Nice to have:\nGo experience\n  \n\nWe require 8 years of experience.",
        "Nice to have:\nGo experience\n\nWe require 8 years of experience.",
    ],
)
def test_a_whitespace_line_after_the_blank_line_does_not_revive_the_hedge(catalog, body: str) -> None:  # type: ignore[no-untyped-def]
    result = evaluate(body, FACTS, POLICY, catalog)
    assert result.verdict == "ineligible"
    assert [[r.rule_id, r.requiredness, r.disposition] for r in result.requirements] == [
        ["experience_years:total_years_minimum", "required", "unmet"]
    ]


def test_whitespace_lines_before_the_list_keep_the_reach(catalog) -> None:  # type: ignore[no-untyped-def]
    """CONTROL: the intended Apple shape still reads as the heading's preference."""
    result = evaluate("Preferred Qualifications  \n\n  \n\n  \n- 5 years of experience.", FACTS, POLICY, catalog)
    assert result.verdict == "eligible"
