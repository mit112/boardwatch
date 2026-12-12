"""A graduation year list and a closed interval have different membership."""

from pathlib import Path

import pytest

from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import EducationTimingFact, Facts, Policy

POLICY = Policy(families={"student_status": "blocker"})


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> RulesCatalog:
    return load_rules(Path(tmp_path_factory.mktemp("no-override")))


def _read(body: str, graduation_yyyymm: int, catalog: RulesCatalog) -> tuple[str, list[str]]:
    facts = Facts(education_timing=EducationTimingFact(graduation_yyyymm=graduation_yyyymm))
    result = evaluate(body, facts, POLICY, catalog)
    return result.verdict, sorted(r.disposition for r in result.requirements)


CASES = [
    pytest.param(
        "Graduating in 2026, 2027, 2028.", 202806, ("eligible", ["met"]),
        id="listed-year-is-met",
    ),
    pytest.param(
        "Graduating in 2026 or 2028.", 202706, ("uncertain", ["unknown"]),
        id="between-listed-years-within-six-months-is-unknown",
    ),
    pytest.param(
        "Graduating in 2025 or 2029.", 202706, ("ineligible", ["unmet"]),
        id="between-listed-years-further-out-is-unmet",
    ),
    pytest.param(
        "Graduating in 2025 to 2029.", 202706, ("eligible", ["met"]),
        id="CONTROL-to-spelling-stays-an-interval",
    ),
    pytest.param(
        "Open only to 2025 and 2029 graduates.", 202706, ("ineligible", ["unmet"]),
        id="alt-arm-between-listed-years-further-out-is-unmet",
    ),
]


@pytest.mark.parametrize(("body", "graduation_yyyymm", "expected"), CASES)
def test_a_graduation_cohort_is_a_set_of_years(
    body: str, graduation_yyyymm: int, expected: tuple[str, list[str]], catalog: RulesCatalog
) -> None:
    assert _read(body, graduation_yyyymm, catalog) == expected
