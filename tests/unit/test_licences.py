"""Issue 902, facts only. No credential should influence an active rule yet."""

from pathlib import Path

import pytest

from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Policy, ProfileRowInvalid, parse_facts

RN = {"type": "rn", "jurisdiction": "US-TX", "status": "pending"}


@pytest.mark.parametrize(
    "change",
    [
        {"type": "unknown"},
        {"jurisdiction": "US-ZZ"},
        {"jurisdiction": "TX"},
        {"status": "unknown"},
        {"compact": "nlc"},
        {"status": "active", "compact": "unknown"},
        {"expires_on": "2025-02-29"},
        {"expires_on": 0},
        {"obtainable_within_days": -1},
        {"obtainable_within_days": True},
        {"eligible_to_obtain": "false"},
        {"eligible_to_obtain": False, "obtainable_within_days": 1},
        {"status": "eligible_to_obtain", "eligible_to_obtain": False},
        {"licence_number": "123"},
    ],
)
def test_invalid_licence_is_refused(change):
    with pytest.raises(ProfileRowInvalid, match=r"professional_licences\."):
        parse_facts({"professional_licences": {"entries": [RN | change], "complete": False}})


@pytest.mark.parametrize(
    "inventory",
    [
        {"entries": []},
        {"complete": True},
        {"complete": "true", "entries": []},
        {"complete": False, "entries": [RN, RN | {"status": "active"}]},
    ],
)
def test_inventory_must_be_explicit_and_unambiguous(inventory):
    with pytest.raises(ProfileRowInvalid, match=r"professional_licences\."):
        parse_facts({"professional_licences": inventory})


def test_pending_implies_no_deadline_and_licences_change_no_verdict(tmp_path: Path):
    catalog = load_rules(tmp_path)
    profile = {"career_field": "nursing", "total_years_experience": 1}
    facts = parse_facts(profile | {"professional_licences": {"complete": False, "entries": [RN]}})
    entry = facts.professional_licences.entries[0]
    assert entry.eligible_to_obtain is None and entry.obtainable_within_days is None
    for text in (
        "Active RN license required.",
        "RN licence or ability to obtain one.",
        "Minimum 5 years of experience required. Active RN license required.",
    ):
        baseline = evaluate(text, parse_facts(profile), Policy(), catalog)
        assert evaluate(text, facts, Policy(), catalog) == baseline
        if "experience" not in text:
            assert not baseline.requirements


def test_inventory_is_private_and_does_not_invalidate_decisions(tmp_path: Path):
    from boardwatch.eligibility.final_gate import gate_facts_key, judge_facts_payload
    from boardwatch.eligibility.hashing import build_identity
    from boardwatch.eligibility.resolve import declared_fields

    base = parse_facts({"highest_degree": "bachelor"})
    updated = parse_facts(
        {
            "highest_degree": "bachelor",
            "professional_licences": {
                "complete": True,
                "entries": [RN],
            },
        }
    )
    assert judge_facts_payload(updated) == {"highest_degree": "bachelor"}
    assert gate_facts_key(updated) == gate_facts_key(base)
    catalog = load_rules(tmp_path)

    def identity(facts):
        return build_identity(
            posting_version_id=1,
            facts=facts,
            policy=Policy(),
            catalog=catalog,
            declared_fields=declared_fields(),
        )

    assert identity(updated) == identity(base)
