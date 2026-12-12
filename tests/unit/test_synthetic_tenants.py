"""The synthetic tenant pack: 120 invented job seekers, 8 occupations x 15 work-authorization
scenarios (`synthetic_tenants/tenants.json` beside this module).

Every tenant must load through the real schema: a resolver only abstains on an off-catalog
choice value, so a typo in the pack would read exactly like a port failure. On top of that,
the work-authorization rules are exercised as a PORTABILITY guard: one country's
sponsorship or right-to-work rule must never clear or reject on another country's fact. The
oracle for that guard is the scenario NAME in the tenant id, never the tenant's facts, so a
fact that has drifted from its scenario cannot make the expected verdict drift with it.

The pack is a mechanical cross, built to cover the fact space. Some combinations could not
exist under immigration law (a plumber on TN status), so it is no guide to who qualifies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from boardwatch.cli.profile_cmd import parse_target_countries
from boardwatch.eligibility.catalog import FieldSpec, RulesCatalog, load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Policy, parse_facts, parse_policy
from boardwatch.rank.role_taxonomy import parse_role_taxonomy

_PACK = Path(__file__).parent / "synthetic_tenants" / "tenants.json"
_TENANTS: list[dict[str, Any]] = json.loads(_PACK.read_text(encoding="utf-8"))
_BY_ID: dict[str, dict[str, Any]] = {str(tenant["id"]): tenant for tenant in _TENANTS}
_TENANT_IDS: list[str] = list(_BY_ID)

_FIELD_GROUPS: frozenset[str] = frozenset({
    "accounting",
    "data",
    "design",
    "mechanical_engineering",
    "nursing",
    "skilled_trades",
    "software",
    "teaching",
})

# scenario -> (home place, needs sponsorship). The oracle: stated here as literals, from
# the scenario name alone, so no tenant fact can ratify its own expected verdict.
_SCENARIOS: dict[str, tuple[str, bool]] = {
    "us_citizen": ("us", False),
    "us_green_card": ("us", False),
    "us_asylee_ead": ("us", False),
    "us_opt": ("us", True),
    "us_stem_opt": ("us", True),
    "us_h1b_transfer": ("us", True),
    "us_tn": ("us", True),
    "uk_no_sponsorship": ("uk", False),
    "uk_needs_sponsorship": ("uk", True),
    "eu_no_sponsorship": ("eu", False),
    "eu_needs_sponsorship": ("eu", True),
    "ca_no_sponsorship": ("ca", False),
    "ca_needs_sponsorship": ("ca", True),
    "in_no_sponsorship": ("in", False),
    "in_needs_sponsorship": ("in", True),
}

# Place -> the country a posting there names.
_COUNTRY: dict[str, str] = {"us": "USA", "uk": "GBR", "eu": "DEU", "ca": "CAN", "in": "IND"}

_SPONSORSHIP_PLACES: dict[str, str] = {
    "us": "the United States",
    "uk": "the United Kingdom",
    "eu": "Europe",
    "ca": "Canada",
    "in": "India",
}
_RIGHT_TO_WORK_PLACES: dict[str, str] = {
    "us": "the United States",
    "uk": "the UK",
    "eu": "the EU",
    "ca": "Canada",
    "in": "India",
}

_POLICY = Policy(families={"work_auth": "blocker"})


def _scenario_of(tenant_id: str) -> str:
    """The scenario half of "<field_group>-<scenario>" (field groups carry no hyphen)."""
    return tenant_id.split("-", 1)[1]


_NO_SPONSORSHIP_IDS: list[str] = [
    tenant_id for tenant_id in _TENANT_IDS if not _SCENARIOS[_scenario_of(tenant_id)][1]
]


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> RulesCatalog:
    """The bundled catalog: an empty config dir holds no rules.yaml override."""
    return load_rules(tmp_path_factory.mktemp("empty-config"))


def test_the_pack_is_the_full_cross_of_fields_and_scenarios() -> None:
    ids = [str(tenant["id"]) for tenant in _TENANTS]
    assert len(ids) == 120
    assert len(set(ids)) == len(ids)  # no duplicates
    assert {str(tenant["field_group"]) for tenant in _TENANTS} == _FIELD_GROUPS
    assert {_scenario_of(tenant_id) for tenant_id in ids} == set(_SCENARIOS)
    assert set(ids) == {
        f"{field_group}-{scenario}" for field_group in _FIELD_GROUPS for scenario in _SCENARIOS
    }
    for tenant in _TENANTS:
        assert str(tenant["id"]).startswith(f"{tenant['field_group']}-")


@pytest.mark.parametrize("tenant_id", _TENANT_IDS)
def test_every_tenant_loads_through_the_real_schema(
    tenant_id: str, catalog: RulesCatalog
) -> None:
    """Each tenant's four documents parse, and no choice value sits outside the catalog.

    The catalog check is the load-bearing half: `Facts` types a choice as a bare string,
    so a typo (`citizien`) parses cleanly and the resolver then abstains on it -- which
    downstream reads as a port failure of the rules, not as a typo in the pack.
    """
    tenant = _BY_ID[tenant_id]
    facts = parse_facts(tenant["facts"])
    policy = parse_policy(tenant["policy"])
    taxonomy = parse_role_taxonomy(tenant["role_taxonomy"])
    parse_target_countries(tenant["target_countries"])
    assert taxonomy.field == tenant["field_group"]
    assert set(policy.families) <= {family.id for family in catalog.families}
    assert facts.field_of_study is None or facts.field_of_study in {
        spec.id for spec in catalog.fields_of_study
    }
    for family in catalog.families:
        fact_value: object = getattr(facts, family.fact)
        if family.answer_type == "structured" and fact_value is None:
            continue
        pairs: list[tuple[FieldSpec, object]] = []
        for field_spec in family.fields:
            if field_spec.type not in ("choice", "choice_set"):
                continue
            value: object = (
                getattr(fact_value, field_spec.name)
                if family.answer_type == "structured"
                else fact_value
            )
            pairs.append((field_spec, value))
        for field_spec, value in pairs:
            where = f"{tenant_id}: {family.id}.{field_spec.name}={value!r}"
            if value is None:
                continue
            if field_spec.type == "choice_set":
                assert isinstance(value, tuple), where
                for entry in value:
                    assert entry in field_spec.choices, where
            else:
                assert isinstance(value, str), where
                assert value in field_spec.choices, where


@pytest.mark.parametrize("tenant_id", _TENANT_IDS)
def test_the_no_sponsorship_rule_decides_only_at_home(
    tenant_id: str, catalog: RulesCatalog
) -> None:
    """A "we do not offer visa sponsorship" sentence decides ONLY for the tenant's home
    place: `ineligible` there when the scenario needs sponsorship, `eligible` when it does
    not, and `uncertain` for every other place -- another country's sponsorship rule must
    never clear or reject on a home-country fact. Exactly one work_auth row must also be
    produced, so the guard cannot pass on a sentence the detector stopped seeing."""
    tenant = _BY_ID[tenant_id]
    facts = parse_facts(tenant["facts"])
    scenario = _scenario_of(tenant_id)
    home, needs_sponsorship = _SCENARIOS[scenario]
    for place, place_text in _SPONSORSHIP_PLACES.items():
        sentence = f"For roles based in {place_text}, we do not offer visa sponsorship."
        result = evaluate(sentence, facts, _POLICY, catalog)
        rows = [
            row
            for row in result.requirements
            if row.rule_id is not None and row.rule_id.startswith("work_auth:")
        ]
        assert len(rows) == 1, f"{tenant_id} / {place}: {sentence!r}"
        if place == home:
            expected = "ineligible" if needs_sponsorship else "eligible"
        else:
            expected = "uncertain"
        assert result.verdict == expected, f"{tenant_id} / {place}: {sentence!r}"


@pytest.mark.parametrize("tenant_id", _NO_SPONSORSHIP_IDS)
def test_the_right_to_work_rule_decides_only_at_home(
    tenant_id: str, catalog: RulesCatalog
) -> None:
    """The same shape for "You must have the right to work in {place}.", for the scenarios
    that need no sponsorship only: `eligible` at home and `uncertain` for another of the five
    places, neither cleared nor rejected."""
    tenant = _BY_ID[tenant_id]
    facts = parse_facts(tenant["facts"])
    home, _needs_sponsorship = _SCENARIOS[_scenario_of(tenant_id)]
    for place, place_text in _RIGHT_TO_WORK_PLACES.items():
        sentence = f"You must have the right to work in {place_text}."
        result = evaluate(sentence, facts, _POLICY, catalog)
        rows = [
            row
            for row in result.requirements
            if row.rule_id is not None and row.rule_id.startswith("work_auth:")
        ]
        assert len(rows) == 1, f"{tenant_id} / {place}: {sentence!r}"
        expected = "eligible" if place == home else "uncertain"
        assert result.verdict == expected, f"{tenant_id} / {place}: {sentence!r}"


@pytest.mark.parametrize("tenant_id", _TENANT_IDS)
def test_a_refusal_that_names_no_place_is_read_where_the_posting_is(
    tenant_id: str, catalog: RulesCatalog
) -> None:
    """The second axis: the same sentence in every country. It never clears a tenant outside their
    home, and the rejection of one who needs a sponsor does not depend on the place."""
    facts = parse_facts(_BY_ID[tenant_id]["facts"])
    home, needs_sponsorship = _SCENARIOS[_scenario_of(tenant_id)]
    for place, country in _COUNTRY.items():
        result = evaluate(
            "We do not offer visa sponsorship.", facts, _POLICY, catalog, frozenset({country})
        )
        cleared = "eligible" if place == home else "uncertain"
        assert result.verdict == ("ineligible" if needs_sponsorship else cleared), (
            f"{tenant_id} / {place}"
        )
