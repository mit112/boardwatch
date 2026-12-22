"""`coverage_order` (T459): choose each project for what it ADDS to those already chosen.

Expected selections are worked out by hand from the fixture texts below, never by calling
`coverage_picks` or `shown_skills` to say what the answer should be.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from boardwatch.projection.declaration import (
    load_declaration,
    projection_digest,
)
from boardwatch.projection.errors import ProjectionError, ProjectionIssue
from boardwatch.projection.pool import CoverageOrder, _coverage_order, projection_candidate
from boardwatch.projection.run import (
    ProjectionRunContext,
    project_for_posting,
    resolve_projection_run,
)
from boardwatch.projection.scoring import SCORERS, coverage_picks
from boardwatch.projection.select import SelectionResult, select
from boardwatch.projection.stamp import APPROVALS_DIR, write_stamp
from boardwatch.tailor.model import Resume
from tests.projection.conftest import ProjectionEnv
from tests.projection.test_projection_cli_approval import FakeTerminal, _run
from tests.projection.test_projection_for_posting import AS_OF, _fake_runner, _settings_over
from tests.projection.test_projection_posting import _engine, _seed
from tests.projection.test_projection_select import (
    CORE,
    POOL,
    TABLE,
    TAXONOMY,
    _budget_compiler,
    _context,
    _entry,
)

SCORER = SCORERS["mean_per_bullet"]

#: Declared in this order. `both` repeats what `kept` shows; `line` names its only skill in the
#: technology line and nowhere in a bullet; `quiet` and `still` name no skill at all.
KEPT = _entry("entry.kept", "Built airflow DAGs and snowflake models")
BOTH = _entry("entry.both", "Built airflow DAGs on snowflake")
LINE = _entry("entry.line", "Wrote a parser").model_copy(
    update={"title": "Line", "subtitle": "Spark, Rust"}
)
SWIFT = _entry("entry.swift", "Shipped features in swift")
QUIET = _entry("entry.quiet", "Organised the potluck")
STILL = _entry("entry.still", "Painted the shed")

IDS = tuple(e.entry_id for e in (BOTH, QUIET, STILL, SWIFT, LINE, KEPT))


def _order(**over: object) -> CoverageOrder:
    fields: dict[str, object] = {
        "keep": ("entry.kept",),
        "order": ("entry.kept", "entry.still", "entry.quiet", "entry.line", "entry.swift",
                  "entry.both"),
        "unless_skills": frozenset({"swift"}),
    }
    return CoverageOrder(**{**fields, **over})  # type: ignore[arg-type]


def _pool(coverage_order: CoverageOrder | None, *, fill_to_page: bool = True):
    return dataclasses.replace(
        POOL,
        resume=Resume(
            header=["Example Candidate"],
            education=[],
            skill_groups=[],
            entries=[CORE, BOTH, QUIET, STILL, SWIFT, LINE, KEPT],
        ),
        candidate_entry_ids=IDS,
        no_match_fallback_ids=(),
        fill_to_page=fill_to_page,
        coverage_order=coverage_order,
    )


def _select(pool, jd: set[str], *, budget: int = 10) -> SelectionResult:
    return select(
        pool, _context(frozenset(jd)), SCORER, table=TABLE, taxonomy=TAXONOMY,
        compile_prefix=_budget_compiler(budget),
    )


# -- the rule ---------------------------------------------------------------------------------


def test_a_project_that_repeats_the_kept_one_loses_to_one_that_adds_a_skill() -> None:
    """`both` shows two of the three job skills and `line` one, but `kept` already shows both of
    `both`'s. `line`'s one skill is printed only on its technology line."""
    result = _select(_pool(_order()), {"airflow", "snowflake", "spark"}, budget=3)

    assert result.by_coverage is True
    assert result.selected_candidate_ids == ("entry.kept", "entry.line")
    # Non-vacuity: the scorer, on the same job, does not reach `line` at all.
    assert _select(_pool(None), {"airflow", "snowflake", "spark"}, budget=3).selected_candidate_ids == (
        "entry.both", "entry.kept",
    )


def test_the_kept_project_is_first_even_when_it_shows_nothing_the_job_asks_for() -> None:
    result = _select(_pool(_order()), {"spark"}, budget=2)
    assert result.selected_candidate_ids == ("entry.kept",)


def test_two_projects_that_add_the_same_amount_go_in_the_tie_order() -> None:
    """`swift` is declared before `line`; the tie order puts `line` first. Room for one of them."""
    result = _select(_pool(_order(unless_skills=frozenset())), {"swift", "spark"}, budget=3)
    assert result.selected_candidate_ids == ("entry.kept", "entry.line")


def test_leftover_room_is_filled_in_the_tie_order_not_the_declared_order() -> None:
    result = _select(_pool(_order()), {"spark"}, budget=5)
    assert result.selected_candidate_ids == ("entry.kept", "entry.line")
    # Declared order would give `both`, `quiet`.
    assert result.fill_added_ids == ("entry.still", "entry.quiet")


def test_equal_gains_are_settled_by_the_tie_order_and_the_gain_is_recounted_each_time() -> None:
    shown = {"b": {"x", "y"}, "a": {"x", "y"}, "c": {"y", "z"}, "d": {"w"}, "e": set()}
    # b ties with a and comes first. Then a adds nothing, c adds z, d adds w: c comes first.
    assert coverage_picks(shown, ()) == ["b", "c", "d"]
    assert coverage_picks(shown, ("d", "a")) == ["d", "a", "c"]
    assert coverage_picks(shown, ("e",)) == ["e", "b", "c", "d"]
    assert coverage_picks({}, ()) == []


def test_a_job_naming_an_excluded_skill_gets_exactly_what_the_scorer_gives() -> None:
    jd = {"swift", "airflow", "spark"}
    result = _select(_pool(_order()), jd, budget=4)
    assert result == _select(_pool(None), jd, budget=4)
    assert result.by_coverage is False
    # Non-vacuity: without the exclusion the same job gets something else.
    assert _select(_pool(_order(unless_skills=frozenset())), jd, budget=4).resume != result.resume


def test_the_page_limit_still_drops_a_kept_project() -> None:
    assert _select(_pool(_order()), {"spark"}, budget=1).selected_candidate_ids == ()


def test_without_fill_to_page_a_project_that_adds_nothing_stays_off_the_page() -> None:
    result = _select(_pool(_order(), fill_to_page=False), {"spark"})
    assert {e.entry_id for e in result.resume.entries} == {"entry.core", "entry.kept", "entry.line"}


def test_a_technology_line_the_page_does_not_print_is_not_counted() -> None:
    """The renderer prints a title-less entry as its heading alone, so its subtitle is unseen."""
    pool = _pool(_order(), fill_to_page=False)
    untitled = [
        e.model_copy(update={"title": None}) if e.entry_id == "entry.line" else e
        for e in pool.resume.entries
    ]
    pool = dataclasses.replace(pool, resume=pool.resume.model_copy(update={"entries": untitled}))
    assert _select(pool, {"spark"}).selected_candidate_ids == ("entry.kept",)


@pytest.mark.parametrize(
    ("kind", "expected"), [("project", "entry.line"), ("experience", "entry.both")]
)
def test_a_pinned_project_counts_as_already_chosen_and_pinned_experience_does_not(
    kind: str, expected: str
) -> None:
    """`both` shows one asked skill (airflow) and is declared before `line`, which shows spark."""
    pinned = _entry("entry.core", "Ran airflow in production").model_copy(update={"kind": kind})
    order = _order(keep=(), order=IDS)
    pool = _pool(order)
    entries = [pinned if e.entry_id == "entry.core" else e for e in pool.resume.entries]
    pool = dataclasses.replace(pool, resume=pool.resume.model_copy(update={"entries": entries}))
    assert _select(pool, {"airflow", "spark"}, budget=2).selected_candidate_ids == (expected,)


def test_an_empty_declaration_and_a_partial_tie_order_fall_back_to_declaration_order(
    tmp_path: Path,
) -> None:
    ids = ("entry.project.one", "entry.project.two")
    empty = _coverage_order(_load(tmp_path, "coverage_order: {}\n"))
    assert empty == CoverageOrder(keep=(), order=ids, unless_skills=frozenset())
    partial = _coverage_order(_load(tmp_path, "coverage_order: {tie_order: [project.two]}\n"))
    assert partial == CoverageOrder(keep=(), order=ids[::-1], unless_skills=frozenset())


# -- the declaration --------------------------------------------------------------------------

DECLARED = """projection_version: 1
shell_source: master_resume.yaml
open_range_label: Present
entries:
  - {entity_id: project.pinned, kind: project, pinned: true, heading: P}
  - {entity_id: project.one, kind: project, pinned: false, heading: A}
  - {entity_id: project.two, kind: project, pinned: false, heading: B}
"""


def _load(tmp_path: Path, extra: str = ""):
    path = tmp_path / "projection.yaml"
    path.write_text(DECLARED + extra, encoding="utf-8")
    return load_declaration(path)


def test_an_absent_coverage_order_is_not_in_the_digest_and_a_present_one_is(tmp_path: Path) -> None:
    """The nightly delivers nothing while an approval is stale, so a declaration that does not use
    the field must keep its digest. `test_the_minimal_declaration_digest_is_the_one_already_stamped`
    pins the value itself; this pins that every form of USING the field moves it."""
    digests = [
        projection_digest(_load(tmp_path, extra))
        for extra in (
            "",
            "coverage_order: {}\n",
            "coverage_order: {keep: [project.one]}\n",
            "coverage_order: {tie_order: [project.one, project.two]}\n",
            "coverage_order: {tie_order: [project.two, project.one]}\n",
            "coverage_order: {unless_skills: [Swift]}\n",
        )
    ]
    assert len(set(digests)) == len(digests)
    assert projection_digest(_load(tmp_path, "coverage_order: null\n")) == digests[0]


@pytest.mark.parametrize("field", ["keep", "tie_order"])
@pytest.mark.parametrize("ids", ["project.pinned", "project.nobody", "project.one, project.one"])
def test_a_list_that_does_not_name_candidates_once_each_is_refused(
    tmp_path: Path, field: str, ids: str
) -> None:
    with pytest.raises(ProjectionError) as exc:
        _load(tmp_path, f"coverage_order: {{{field}: [{ids}]}}\n")
    assert exc.value.violation.issue is ProjectionIssue.MALFORMED_DECLARATION
    assert f"coverage_order.{field}" in exc.value.violation.message


# -- the run and the manifest -----------------------------------------------------------------


def _declare(env: ProjectionEnv, block: str, *, approve: bool = True) -> None:
    env.declaration.write_text(
        env.declaration.read_text(encoding="utf-8") + block, encoding="utf-8"
    )
    if not approve:
        return
    candidate = projection_candidate(
        env.bundle_root, env.declaration, config_dir=env.config_dir, as_of=date(2026, 8, 13)
    )
    write_stamp(
        env.config_dir,
        digest=candidate.projection_digest,
        bundle_digest=candidate.bundle_digest,
        content_digest=candidate.content_digest,
        approved_at=datetime(2026, 8, 13, 12, tzinfo=UTC),
    )


def _lead(
    env: ProjectionEnv, tmp_path: Path, scorer_id: str | None
) -> tuple[ProjectionRunContext, dict[str, object], object]:
    settings = _settings_over(env, tmp_path)
    engine = _engine(settings)
    posting_id = _seed(engine, settings, status="open")
    ctx = resolve_projection_run(
        engine, settings, bundle_root=env.bundle_root, declaration_path=env.declaration,
        scorer_id=scorer_id, as_of=AS_OF,
    )
    result = project_for_posting(
        ctx, engine, settings, posting_id, out_dir=tmp_path / "lead", compile_runner=_fake_runner
    )
    return ctx, json.loads(result.manifest_path.read_bytes()), result.lineage


KEEP_PANTRY = "\ncoverage_order: {keep: [project.packet-pantry], tie_order: []}\n"


def test_the_declaration_decides_when_no_scorer_is_named(
    projection_env: ProjectionEnv, tmp_path: Path
) -> None:
    """The nightly's path: it names no scorer, and the manifest says which rule chose."""
    _declare(projection_env, KEEP_PANTRY)
    ctx, manifest, lineage = _lead(projection_env, tmp_path, None)
    assert ctx.pool.coverage_order == CoverageOrder(
        keep=("entry.project.packet-pantry",),
        order=("entry.project.packet-pantry",),
        unless_skills=frozenset(),
    )
    assert manifest["scorer_id"] == lineage.scorer_id == "coverage_order"
    assert "entry.project.packet-pantry" in manifest["selected_entry_ids"]


def test_a_declaration_without_the_field_still_runs_the_default_scorer(
    projection_env: ProjectionEnv, tmp_path: Path
) -> None:
    _, manifest, lineage = _lead(projection_env, tmp_path, None)
    assert manifest["scorer_id"] == lineage.scorer_id == "mean_per_bullet"


def test_naming_a_scorer_overrides_the_declaration(
    projection_env: ProjectionEnv, tmp_path: Path
) -> None:
    _declare(projection_env, KEEP_PANTRY)
    ctx, manifest, _ = _lead(projection_env, tmp_path, "total_distinct")
    assert ctx.pool.coverage_order is None
    assert manifest["scorer_id"] == "total_distinct"


# -- the approval -----------------------------------------------------------------------------


def test_the_owner_is_shown_how_projects_are_chosen(
    monkeypatch: pytest.MonkeyPatch, example_declaration: Path
) -> None:
    body = example_declaration.read_text(encoding="utf-8")
    example_declaration.write_text(
        body + "\ncoverage_order: {keep: [project.packet-pantry], unless_skills: [Swift]}\n",
        encoding="utf-8",
    )
    terminal = FakeTerminal()
    assert _run(terminal, monkeypatch, example_declaration).exit_code == 0
    shown = "\n".join(terminal.shown)
    assert "always first: entry.project.packet-pantry" in shown
    assert "not used for jobs naming: Swift" in shown


def test_a_skill_the_taxonomy_does_not_have_is_refused_before_the_prompt(
    monkeypatch: pytest.MonkeyPatch, example_declaration: Path
) -> None:
    """`iOS` reads right and matches no job: the taxonomy spells it `iOS/Swift (mobile)`."""
    body = example_declaration.read_text(encoding="utf-8")
    example_declaration.write_text(
        body + "\ncoverage_order: {unless_skills: [Swift, iOS]}\n", encoding="utf-8"
    )
    terminal = FakeTerminal()
    result = _run(terminal, monkeypatch, example_declaration)
    assert result.exit_code == 1
    assert result.output.rstrip().endswith("never match a job: iOS")
    assert terminal.shown == []
    assert not (example_declaration.parent / APPROVALS_DIR).exists()
