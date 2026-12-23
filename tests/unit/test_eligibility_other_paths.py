"""A years bar that is not this person's bar (T474, T483): a second route, a level ladder's higher
rung, an accepted combination of education and experience.

The verdicts over whole sentences are corpus rows (m2386 on). Here: what the verdict cannot show,
and the catalog's refusals.
"""

import re
from pathlib import Path

import pytest
import yaml

from boardwatch.eligibility.catalog import CatalogError, bundled_rules_text, load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Facts, Policy
from boardwatch.eligibility.resolve import declared_fields

_POLICY = Policy(families={"experience_years": "blocker", "degree": "ignore"})
_ROUTES = (
    "Bachelor's degree in Computer Science and 5 years of related experience; or\n"
    "Master's degree in Computer Science and 1 year of related experience."
)


def _rationales(tmp_path: Path, body: str, **facts: object) -> list[tuple[str, str]]:
    result = evaluate(body, Facts.model_validate(facts), _POLICY, load_rules(tmp_path))
    return [(r.disposition, r.rationale) for r in result.requirements]


def test_the_waiver_quotes_the_route_the_profile_meets(tmp_path: Path) -> None:
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=1, highest_degree="master")
    assert rows[0] == (
        "unknown",
        "the posting offers another route: or Master's degree in Computer Science and 1 year of "
        "related experience.",
    )


def test_an_undeclared_degree_names_the_missing_field(tmp_path: Path) -> None:
    """The keystone: a rule that reads a field the profile lacks abstains on that field by name."""
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=1)
    assert rows[0] == ("unknown", "missing_profile_field:highest_degree")
    assert "highest_degree" in declared_fields()["experience_years"]


def test_a_degree_not_stated_is_a_missing_field_too(tmp_path: Path) -> None:
    rows = _rationales(
        tmp_path, _ROUTES, total_years_experience=1, highest_degree="prefer_not_to_say"
    )
    assert rows[0] == ("unknown", "missing_profile_field:highest_degree")


def test_a_character_that_only_folds_onto_a_numeral_is_no_level(tmp_path: Path) -> None:
    body = "Level \u0130: 5 years of experience.\nLevel II: 6 years of experience."
    assert {d for d, _ in _rationales(tmp_path, body, total_years_experience=1)} == {"unmet"}


def test_a_route_past_the_bound_is_not_read(tmp_path: Path) -> None:
    """The bound keeps a body of nothing but OR lines linear; eight lines away is still read."""
    far = "Master's degree and 1 year of C# experience."
    near, past = ("9 years of C# experience; or\n" * n + far for n in (8, 9))
    facts = {"total_years_experience": 1, "highest_degree": "master"}
    assert _rationales(tmp_path, near, **facts)[0][0] == "unknown"
    assert _rationales(tmp_path, past, **facts)[0][0] == "unmet"
    near, past = (f"{far[:-1]}; or\n" + "9 years of C# experience; or\n" * n for n in (8, 9))
    assert _rationales(tmp_path, near, **facts)[-1][0] == "unknown"
    assert _rationales(tmp_path, past, **facts)[-1][0] == "unmet"


def test_a_route_with_more_years_than_the_profile_waives_nothing(tmp_path: Path) -> None:
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=0, highest_degree="doctorate")
    assert rows[0][0] == "unmet"


def test_the_waiver_names_the_level_the_bar_belongs_to(tmp_path: Path) -> None:
    body = (
        "Software Developer I\n1 year of C# experience.\n"
        "Software Developer II\nRequirements:\n6 years of C# experience."
    )
    rows = _rationales(tmp_path, body, total_years_experience=1)
    assert rows[1] == (
        "unknown", "the bar belongs to a higher level of this posting: Software Developer II"
    )


_LIVE_BAND = Policy(
    families={"experience_years": "blocker", "degree": "ignore"},
    near_miss_years_ceilings={"experience_years": 1},
)
_KLA = (
    "Doctorate (Academic) Degree and 0 years related work experience; Master's Level Degree and "
    "related work experience of 3 years; Bachelor's Level Degree and related work experience of "
    "5 years"
)


@pytest.mark.parametrize(
    ("degree", "verdict"), [("bachelor", "ineligible"), ("master", "ineligible"),
                            ("doctorate", "uncertain")],
)
def test_each_degree_reads_its_own_item_of_the_list(
    tmp_path: Path, degree: str, verdict: str
) -> None:
    """T482: the master's route reads 3 years, so the doctorate's 0 clears nobody else."""
    facts = Facts.model_validate({"total_years_experience": 1, "highest_degree": degree})
    result = evaluate(_KLA, facts, _LIVE_BAND, load_rules(tmp_path))
    assert result.verdict == verdict
    assert [_KLA[slice(*r.jd_locator["span"])] for r in result.requirements][1:] == [
        "experience of 3 years", "experience of 5 years",
    ]


@pytest.mark.parametrize(("years", "disposition"), [(2, "unknown"), (3, "unknown"), (4, "unmet")])
def test_the_combination_credits_two_years_and_quotes_the_clause(
    tmp_path: Path, years: int, disposition: str
) -> None:
    """T483, the owner's ruling: one year and a master's reach a bar of 3 and not one of 4."""
    body = f"{years} years experience or equivalent combination of education and experience."
    facts = Facts.model_validate({"total_years_experience": 1, "highest_degree": "master"})
    (row,) = evaluate(body, facts, _LIVE_BAND, load_rules(tmp_path)).requirements
    assert row.disposition == disposition
    assert (disposition == "unmet") != row.rationale.endswith(
        "counts as 2 years of it: equivalent combination of education and experience"
    )


def test_an_undeclared_degree_names_the_missing_field_for_a_combination(tmp_path: Path) -> None:
    body = "4 years experience or equivalent combination of education and experience."
    assert _rationales(tmp_path, body, total_years_experience=2) == [
        ("unknown", "missing_profile_field:highest_degree")
    ]
    assert _rationales(tmp_path, body, total_years_experience=1)[0][0] == "unmet"


def _override(tmp_path: Path, key: str, value: object) -> Path:
    document = yaml.safe_load(bundled_rules_text())
    family = next(f for f in document["families"] if f["id"] == "experience_years")
    family[key] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("key", ["route_degrees", "ladder_label", "combination_escape", "combination_years",
                                 "credit_before_count"])
def test_only_the_years_family_may_declare_the_keys(tmp_path: Path, key: str) -> None:
    """Another family's resolver does not declare `highest_degree`, so a changed degree would
    change its verdict under the same input identity."""
    document = yaml.safe_load(bundled_rules_text())
    value = {
        "route_degrees": {"master": "master"},
        "ladder_label": "level (?P<rung>i)",
        "combination_escape": "combination",
        "combination_years": {"master": 2},
        "credit_before_count": "substitutes for",
    }[key]
    next(f for f in document["families"] if f["id"] == "clearance")[key] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(CatalogError, match="only the family that reads total_years_experience"):
        load_rules(tmp_path)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("route_degrees", {"diploma": "diploma"}, "route_degrees names diploma"),
        ("route_degrees", ["master"], "must map a degree choice to a regex"),
        ("combination_years", {"diploma": 2}, "combination_years names diploma"),
        ("combination_years", {"master": "two"}, "must map a degree choice to whole years"),
        ("combination_years", {}, "combination_escape needs combination_years"),
        ("ladder_label", r"level\s+\d", "must capture the level in a group 'rung'"),
    ],
)
def test_the_catalog_refuses_a_key_the_engine_could_not_read(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    with pytest.raises(CatalogError, match=re.escape(message)):
        load_rules(_override(tmp_path, key, value))
