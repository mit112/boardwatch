"""A years bar that is not this person's bar (T474): a second route, a level ladder's higher rung.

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


def _override(tmp_path: Path, key: str, value: object) -> Path:
    document = yaml.safe_load(bundled_rules_text())
    family = next(f for f in document["families"] if f["id"] == "experience_years")
    family[key] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("route_degrees", {"diploma": "diploma"}, "route_degrees names diploma"),
        ("route_degrees", ["master"], "must map a degree choice to a regex"),
        ("ladder_label", r"level\s+\d", "must capture the level in a group 'rung'"),
    ],
)
def test_the_catalog_refuses_a_key_the_engine_could_not_read(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    with pytest.raises(CatalogError, match=re.escape(message)):
        load_rules(_override(tmp_path, key, value))
