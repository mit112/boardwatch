"""T514: a lane copy is held when the employer's own posting of that requisition reads ineligible.

An aggregator's text is often shorter than the full ad and leaves out the bar, so the rules clear the
copy and reject the employer's posting. Expected rows are read from the ticket's text: which posting
survives, never only a count.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import Engine, insert, select, update
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.eligibility import final_gate
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import Policy
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.eligibility.preflight import current_judge_inputs
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import current_posting_versions, save_profile
from boardwatch.store.tables import companies, job_dispositions, jobs, posting_versions, postings
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_slate_direct_share import _ROUTES_TOML
from tests.unit.test_top_requisition_twin import WD, _artifact_only

NOW = utcnow()
# The only text here that makes a rule fire, with `highest_degree none` and degree as a blocker.
BAR = "We are hiring a backend engineer. A Bachelor's degree is required."
PLAIN = "We are hiring a backend engineer."
SAME = WD.format(site="Global", req="R-785495")
OTHER = WD.format(site="Global", req="R-785496")
ELSEWHERE = "https://boards.greenhouse.io/beta/jobs/111111"

# (provider, url, body, title). One company per row; row order is rank order.
Row = tuple[str, str, str, str]
LANE: Row = ("jobapps", SAME, PLAIN, "Backend Engineer")
BOARD: Row = ("workday", SAME, BAR, "Backend Engineer II")
FILLER: Row = ("greenhouse", ELSEWHERE, PLAIN, "Platform Engineer")


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    write_bundled_role_taxonomy(tmp_path / "data")
    return tmp_path / "data"


def _seed(data_dir: Path, rows: Sequence[Row]) -> tuple[Engine, list[int]]:
    engine = get_engine(data_dir)
    ensure_schema(engine)
    ids: list[int] = []
    with engine.begin() as conn:
        save_profile(
            conn, text="Backend engineer.", target_titles=[], exclude_titles=["intern"],
            locations=[], remote_only=False, skills=[], taxonomy_version="t",
            resume_max_pages=1,
        )
        for offset, (provider, url, body, title) in enumerate(rows):
            company_id = int(conn.execute(insert(companies).values(
                name=f"Acme{offset}", provider=provider, slug=f"acme{offset}",
                source="user", watched=True,
            )).inserted_primary_key[0])
            job_id = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
            posting_id = int(insert_posting(conn,
                company_id=company_id, job_id=job_id, provider_posting_id=f"pp-{offset}",
                title=title, normalized_title=title.casefold(), url=url,
                locations_json=[f"City {offset}, TX"], remote_policy="onsite",
                posted_at=NOW - timedelta(days=offset), first_seen_at=NOW, last_seen_at=NOW,
                status="open", consecutive_missing=0, content_hash=f"hash-{offset}",
                body_text=body,
            ))
            conn.execute(insert(posting_versions).values(
                posting_id=posting_id, content_hash=f"hash-{offset}", body_text=body,
                captured_at=NOW, capture_reason="new",
            ))
            ids.append(posting_id)
    for args in (
        ["eligibility", "facts", "set", "highest_degree", "none"],
        ["eligibility", "policy", "set", "degree", "blocker"],
        ["eligibility", "run"],
    ):
        result = CliRunner().invoke(app, ["--data-dir", str(data_dir), *args])
        assert result.exit_code == 0, result.stdout
    return engine, ids


def _judge(engine: Engine, data_dir: Path, posting_id: int, decision: str) -> None:
    settings = load_settings(data_dir=data_dir)
    with engine.begin() as conn:
        facts, band = current_judge_inputs(conn, settings)
        assert facts is not None
        version = current_posting_versions(conn, [posting_id])[posting_id]
        final_gate.record_gate_verdict(
            conn, posting_version_id=version.posting_version_id, jd_text=version.body_text,
            facts=facts, policy=Policy(), catalog=load_rules(settings.config_dir),
            verdict=OracleVerdict(
                label=str(posting_id), decision=decision,
                reason="clearance" if decision == "ineligible" else None,
                evidence=version.body_text if decision == "ineligible" else "",
                confidence="high", seniority_fit="yes",
            ),
            model=settings.gate.model, effort=final_gate.gate_effort_key(settings.gate.effort),
            target_band=band,
        )


def _rank(
    engine: Engine, data_dir: Path, *, limit: int = 10, share: float = 0.0, **kw: object
) -> RankedResults:
    settings = load_settings(data_dir=data_dir)
    settings = settings.model_copy(update={
        "slate_direct_share": share,
        "gate": settings.gate.model_copy(update={"enabled": True, "seniority_hold": True}),
    })
    return rank_open_postings(
        engine, settings, limit=limit, output_console=Console(file=StringIO()), **kw,  # type: ignore[arg-type]
    )


def _visible(results: RankedResults) -> list[int]:
    return [p.posting_id for p in results.visible]


def _reconciles(r: RankedResults) -> bool:
    return r.considered == (
        len(r.visible) + r.skipped_not_new + r.hidden_hard_filter + r.hidden_non_swe
        + r.hidden_zero_signal + r.hidden_over_seniority + r.hidden_ineligible
        + r.hidden_duplicate + r.hidden_applied + r.hidden_handled + r.hidden_slate_cap
        + r.hidden_cluster_cap + r.hidden_lane_copy + r.hidden_requisition_twin
        + r.hidden_application_limit + r.hidden_shared_ad + r.hidden_dormant_board
        + r.hidden_below_cutoff
    )


def _dispositions(engine: Engine, posting_id: int) -> list[str]:
    with engine.connect() as conn:
        return [str(row.disposition) for row in conn.execute(
            select(job_dispositions.c.disposition)
            .join(postings, postings.c.job_id == job_dispositions.c.job_id)
            .where(postings.c.id == posting_id)
        )]


def test_a_lane_copy_of_a_barred_board_posting_is_held(data_dir: Path) -> None:
    engine, (lane, board, filler) = _seed(data_dir, [LANE, BOARD, FILLER])

    results = _rank(engine, data_dir)

    assert _visible(results) == [filler]
    assert results.hidden_requisition_twin == 1
    assert results.hidden_ineligible == 1
    assert _dispositions(engine, lane) == []
    assert lane not in _visible(results) and board not in _visible(results)
    assert _reconciles(results)


def test_the_held_slot_refills_and_the_direct_share_counts_still_add_up(data_dir: Path) -> None:
    engine, (_, _, filler) = _seed(data_dir, [LANE, BOARD, FILLER])
    (data_dir / "apply-routes.toml").write_text(_ROUTES_TOML)

    results = _rank(engine, data_dir, limit=1, share=0.5)

    assert _visible(results) == [filler]
    assert results.direct_share is not None and results.direct_share.state == "measured"
    assert results.hidden_requisition_twin == 1
    assert _reconciles(results)


def test_the_judges_ineligible_on_the_board_posting_counts_too(data_dir: Path) -> None:
    engine, (lane, board) = _seed(data_dir, [LANE, ("workday", SAME, PLAIN, "Backend Engineer II")])
    _judge(engine, data_dir, board, "ineligible")

    results = _rank(engine, data_dir)

    assert _visible(results) == []
    assert results.hidden_requisition_twin == 1
    assert _dispositions(engine, lane) == []


@pytest.mark.parametrize("case", ["uncertain", "eligible", "closed", "other_requisition"])
def test_the_lane_copy_is_delivered(data_dir: Path, case: str) -> None:
    board: Row = {
        "uncertain": ("workday", SAME, PLAIN, "Backend Engineer II"),
        "eligible": ("workday", SAME, PLAIN, "Backend Engineer II"),
        "closed": BOARD,
        "other_requisition": ("workday", OTHER, BAR, "Backend Engineer II"),
    }[case]
    engine, (lane, board_id) = _seed(data_dir, [LANE, board])
    if case == "eligible":
        # Both cleared, so the newer lane copy still ranks first.
        _judge(engine, data_dir, lane, "eligible")
        _judge(engine, data_dir, board_id, "eligible")
    if case == "closed":
        with engine.begin() as conn:
            conn.execute(update(postings).where(postings.c.id == board_id).values(status="closed"))

    results = _rank(engine, data_dir)

    assert _visible(results) == [lane]
    # With the board posting open and readable on the same slate, D-654 holds IT, as before.
    assert results.hidden_requisition_twin == (1 if case in ("uncertain", "eligible") else 0)
    assert _reconciles(results)


@pytest.mark.parametrize("title", ["Backend Engineer III", "Backend Engineer Intern"])
def test_a_second_board_posting_that_is_not_ineligible_releases(
    data_dir: Path, title: str
) -> None:
    """The second title is vetoed before the eligibility hide; its verdict still counts."""
    engine, (lane, _, second) = _seed(data_dir, [LANE, BOARD, ("workday", SAME, PLAIN, title)])

    results = _rank(engine, data_dir)

    # With the second board posting on the slate, D-654 holds nothing either: the lane ranks first.
    assert _visible(results)[0] == lane
    assert results.hidden_ineligible == 1
    assert (second in _visible(results)) is False
    assert results.hidden_requisition_twin == (0 if "Intern" in title else 1)


def test_two_board_postings_of_one_requisition_do_not_hold_each_other(data_dir: Path) -> None:
    engine, (second, _) = _seed(data_dir, [("workday", SAME, PLAIN, "Backend Engineer"), BOARD])

    results = _rank(engine, data_dir)

    assert _visible(results) == [second]
    assert results.hidden_requisition_twin == 0


def test_a_lane_copy_delivered_before_is_not_held(data_dir: Path) -> None:
    engine, (lane, _) = _seed(data_dir, [LANE, BOARD])
    _artifact_only(engine, lane)

    results = _rank(engine, data_dir)

    assert _visible(results) == [lane]
    assert results.hidden_requisition_twin == 0


@pytest.mark.parametrize(("body", "waits"), [(BAR, False), (PLAIN, True)])
def test_a_held_copy_below_the_cutoff_does_not_wait(
    data_dir: Path, body: str, waits: bool
) -> None:
    engine, (first, lane, _) = _seed(data_dir, [
        ("greenhouse", ELSEWHERE, PLAIN, "Platform Engineer"),
        LANE,
        ("workday", SAME, body, "Backend Engineer II"),
    ])
    _judge(engine, data_dir, first, "eligible")
    _judge(engine, data_dir, lane, "eligible")

    results = _rank(engine, data_dir, limit=1)

    assert _visible(results) == [first]
    assert (lane in [p.posting_id for p in results.below_cutoff_cleared]) is waits
    assert _reconciles(results)


def test_include_ineligible_holds_nothing(data_dir: Path) -> None:
    engine, (lane, board) = _seed(data_dir, [LANE, BOARD])

    results = _rank(engine, data_dir, include_ineligible=True)

    assert lane in _visible(results)


def test_a_fresh_window_holds_nothing(data_dir: Path) -> None:
    """A window sees only part of the store, so it cannot say that every board posting is barred."""
    engine, (lane, _) = _seed(data_dir, [LANE, BOARD])

    results = _rank(engine, data_dir, first_seen_since=NOW - timedelta(days=1))

    assert _visible(results) == [lane]
