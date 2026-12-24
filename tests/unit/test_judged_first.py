"""T449: inside a tier, the ranker puts postings the judge cleared first and those it already read above
band last. Seeded through the lane's own write (`record_gate_verdict`); every expected order is
hand-read from the seeded scores and readings, never from the module's own sort."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import Engine, insert, select, update

from boardwatch.cli.top_cmd import (
    RankedPosting,
    interleave_direct,
    move_last,
    rank_open_postings,
)
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.eligibility import final_gate
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import Policy
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.eligibility.preflight import current_judge_inputs
from boardwatch.pipeline.slate_cut import gate_readings
from boardwatch.rank.heuristic import Score
from boardwatch.rank.slate_order import IN_BAND, OPEN, REST
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.queries import current_posting_versions
from tests.unit import test_slate_direct_share as direct_share
from tests.unit import test_sponsor_tiebreak as sponsors
from tests.unit.test_slate_direct_share import _ROUTES_TOML, _reconciles, _seed

# `_seed`: agg1 and agg2 outscore dir1 and dir2, all four in one tier.


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _read(engine: Engine, data_dir: Path, posting_id: int, decision: str, seniority: str) -> None:
    settings = load_settings(data_dir=data_dir)
    with engine.begin() as conn:
        facts, band = current_judge_inputs(conn, settings)
        assert facts is not None
        version = current_posting_versions(conn, [posting_id])[posting_id]
        final_gate.record_gate_verdict(
            conn, posting_version_id=version.posting_version_id, jd_text=version.body_text,
            facts=facts, policy=Policy(), catalog=load_rules(settings.config_dir),
            verdict=OracleVerdict(
                label=str(posting_id), decision=decision, reason=None, evidence="",
                confidence="high", seniority_fit=seniority,
            ),
            model=settings.gate.model, effort=final_gate.gate_effort_key(settings.gate.effort),
            target_band=band,
        )


def _order(
    data_dir: Path, *, hold: bool, share: float = 0.0, limit: int = 4, gate: bool = True
) -> list[int]:
    settings = load_settings(data_dir=data_dir)
    settings = settings.model_copy(update={
        "slate_direct_share": share,
        "gate": settings.gate.model_copy(update={"enabled": gate, "seniority_hold": hold}),
    })
    ranked = rank_open_postings(
        get_engine(data_dir), settings, limit=limit, record_surfaced=False,
        output_console=Console(file=StringIO(), width=200),
    )
    assert ranked.considered == 4 and _reconciles(ranked)
    return [p.posting_id for p in ranked.visible]


def test_a_cleared_lead_leads_its_tier_and_an_above_band_one_trails_it(env: Path) -> None:
    ids = _seed(env)
    engine = get_engine(env)
    _read(engine, env, ids["agg1"], "eligible", "no")
    _read(engine, env, ids["dir1"], "eligible", "yes")
    _read(engine, env, ids["dir2"], "eligible", "unclear")
    # The readings put all but agg2 in tier 1 (decided eligible); agg2 is unread.
    tier_one = [i for i in _order(env, hold=True) if i != ids["agg2"]]
    assert tier_one == [ids["dir1"], ids["dir2"], ids["agg1"]]
    # The one slot goes to the lead the judge cleared, not to the best score it read above band.
    assert _order(env, hold=True, limit=1) == [ids["dir1"]]


@pytest.mark.parametrize(("gate", "hold"), [(True, False), (False, True)])
def test_with_the_gate_or_its_hold_off_the_order_is_the_score_order(
    env: Path, gate: bool, hold: bool
) -> None:
    ids = _seed(env)
    engine = get_engine(env)
    _read(engine, env, ids["agg1"], "eligible", "no")
    _read(engine, env, ids["dir1"], "eligible", "yes")
    tier_one = [i for i in _order(env, gate=gate, hold=hold) if i in (ids["agg1"], ids["dir1"])]
    assert tier_one == [ids["agg1"], ids["dir1"]]


def test_the_direct_share_lifts_an_open_lead_over_a_cleared_one_but_never_a_read_above_band(
    env: Path,
) -> None:
    """The owner's share (D-674) outranks the judge's order among leads that may still be good."""
    ids = _seed(env)
    (env.parent / "cfg").mkdir(exist_ok=True)
    (env.parent / "cfg" / "apply-routes.toml").write_text(_ROUTES_TOML)
    engine = get_engine(env)
    _read(engine, env, ids["agg1"], "eligible", "yes")
    _read(engine, env, ids["dir1"], "eligible", "unclear")
    _read(engine, env, ids["dir2"], "eligible", "no")
    order = [i for i in _order(env, hold=True, share=1.0) if i != ids["agg2"]]
    assert order == [ids["dir1"], ids["agg1"], ids["dir2"]]


def test_the_share_runs_over_cleared_and_open_leads_together_and_the_rest_apart() -> None:
    def lead(name: str, judged: int) -> RankedPosting:
        return RankedPosting(
            posting_id=0, title=name, company="c", score=Score(0.0, {}, 0, 0), why="", tier=1,
            judged=judged,
        )

    rows = [lead(n, g) for n, g in [
        ("O1", IN_BAND), ("O2", IN_BAND), ("D1", IN_BAND),
        ("O3", OPEN), ("D2", OPEN), ("O4", REST), ("D3", REST),
    ]]
    reserved: dict[int, int] = {}
    out = interleave_direct(rows, lambda r: r.title.startswith("D"), 0.5, reserved=reserved)
    # Cleared and open: D1 at 0 (0 < 0.5), O1, D2 at 2 (1 < 1.5), then O2, O3. The rest: D3, O4.
    assert [r.title for r in out] == ["D1", "O1", "D2", "O2", "O3", "D3", "O4"]
    assert reserved == {1: 3}


def _lead(name: str, judged: int) -> RankedPosting:
    return RankedPosting(
        posting_id=0, title=name, company="c", score=Score(0.0, {}, 0, 0), why="", tier=1,
        judged=judged,
    )


def test_a_last_host_goes_last_in_its_judged_group_and_not_in_its_tier() -> None:
    """T468. `I` names are on a listed host, `D` names are direct, `O` names are neither."""
    rows = [_lead(n, g) for n, g in [
        ("I1", IN_BAND), ("O1", IN_BAND), ("O2", IN_BAND),
        ("D1", OPEN), ("I2", OPEN), ("O3", OPEN), ("I3", REST), ("O4", REST),
    ]]
    # The owner's share lifts D1, not judged yet, to the top. I1 then goes behind O2, the last
    # other cleared lead, and stays ahead of O3; no other lead changes places.
    shared = interleave_direct(rows, lambda r: r.title.startswith("D"), 0.5)
    assert [r.title for r in shared] == ["D1", "I1", "O1", "O2", "I2", "O3", "I3", "O4"]
    last = move_last(shared, lambda r: r.title.startswith("I"))
    assert [r.title for r in last] == ["D1", "O1", "O2", "I1", "O3", "I2", "O4", "I3"]


def test_a_group_with_only_last_hosts_keeps_its_place() -> None:
    rows = [_lead(n, g) for n, g in [("I1", IN_BAND), ("O1", OPEN), ("I2", REST)]]
    last = move_last(rows, lambda r: r.title.startswith("I"))
    assert [r.title for r in last] == ["I1", "O1", "I2"]


def test_a_cleared_lead_on_a_last_host_takes_the_slot_of_one_read_above_level(env: Path) -> None:
    ids = _seed(env)
    (env.parent / "cfg").mkdir(exist_ok=True)
    (env.parent / "cfg" / "apply-routes.toml").write_text(
        _ROUTES_TOML + 'last_hosts = ["linkedin.com"]\n'
    )
    engine = get_engine(env)
    _read(engine, env, ids["agg1"], "eligible", "yes")
    _read(engine, env, ids["dir1"], "eligible", "yes")
    _read(engine, env, ids["dir2"], "eligible", "no")
    order = [i for i in _order(env, hold=True, share=0.5) if i != ids["agg2"]]
    assert order == [ids["dir1"], ids["agg1"], ids["dir2"]]


def test_an_entry_statement_lifts_a_lead_read_above_level_out_of_the_last_group(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T475, at the ranker and at the slate cut. Both ads are read above level; agg1 scores higher
    and says nothing, dir1 says who it is for."""
    monkeypatch.setattr(direct_share, "WEAK", direct_share.WEAK + "\n0 to 4 years of experience.")
    ids = _seed(env)
    engine = get_engine(env)
    with engine.begin() as conn:
        conn.execute(update(tables.profile).values(target_seniority_band="entry"))
    _read(engine, env, ids["agg1"], "eligible", "no")
    _read(engine, env, ids["dir1"], "eligible", "no")
    order = [i for i in _order(env, hold=True) if i in (ids["agg1"], ids["dir1"])]
    assert order == [ids["dir1"], ids["agg1"]]
    _decisions, levels, band = gate_readings(
        engine, load_settings(data_dir=env), [ids["agg1"], ids["dir1"]]
    )
    assert (band, levels) == ("entry", {ids["agg1"]: "no", ids["dir1"]: "unclear"})


@pytest.mark.parametrize(("band", "fit"), [("entry", "yes"), ("mid", "no")])
def test_only_a_no_is_released_and_only_for_an_entry_target(
    env: Path, monkeypatch: pytest.MonkeyPatch, band: str, fit: str
) -> None:
    """T475. dir1's ad carries the entry statement; agg1's `no` makes the release pass run."""
    monkeypatch.setattr(direct_share, "WEAK", direct_share.WEAK + "\n0 to 4 years of experience.")
    ids = _seed(env)
    engine = get_engine(env)
    with engine.begin() as conn:
        conn.execute(update(tables.profile).values(target_seniority_band=band))
    _read(engine, env, ids["dir1"], "eligible", fit)
    _read(engine, env, ids["agg1"], "eligible", "no")
    levels = gate_readings(engine, load_settings(data_dir=env), [ids["dir1"], ids["agg1"]])[1]
    assert levels == {ids["dir1"]: fit, ids["agg1"]: "no"}


@pytest.mark.parametrize("sponsor_index", [False, True])
def test_the_reading_moves_a_lead_inside_its_tier_and_never_below_a_lower_one(
    env: Path, monkeypatch: pytest.MonkeyPatch, sponsor_index: bool
) -> None:
    """The sponsor fixture: by score B, A, D, C, or A first once its filer flag breaks its near tie
    with B; X, the top score, is rejected and alone in the lowest tier. All four are read eligible,
    so they share tier 1. A, read above band, goes behind B, D and C on either sort, and stays
    ahead of X, whose own group (unread) would put it first if the group outranked the tier."""
    ids = sponsors._setup(env, monkeypatch, sponsors.NEEDS)
    if sponsor_index:
        sponsors._write_index(env.parent / "cfg")
    for name in "BCD":
        _read(get_engine(env), env, ids[name], "eligible", "unclear")
    _read(get_engine(env), env, ids["A"], "eligible", "no")
    settings = load_settings(data_dir=env)
    settings = settings.model_copy(update={
        "gate": settings.gate.model_copy(update={"enabled": True, "seniority_hold": True}),
    })
    out = StringIO()
    ranked = rank_open_postings(
        get_engine(env), settings, limit=5, record_surfaced=False, include_ineligible=True,
        output_console=Console(file=out, width=200),
    )
    assert ("carry an H-1B filer flag" in out.getvalue()) is sponsor_index
    assert sponsors._order(ranked, ids) == "BDCAX"


def _found(engine: Engine, posting_id: int, days: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings).where(tables.postings.c.id == posting_id)
            .values(first_seen_at=utcnow() - timedelta(days=days))
        )


def test_an_unread_job_found_this_week_leads_a_cleared_older_one(env: Path) -> None:
    """T489. agg1 is cleared, found 60 days ago; agg2 cleared 20 days ago; dir1 has no level reading
    and is new; dir2 is new and read above level. Scores: agg1 and agg2 above dir1 and dir2."""
    ids = _seed(env)
    engine = get_engine(env)
    for name, fit, days in [
        ("agg1", "yes", 60), ("agg2", "yes", 20), ("dir1", "unclear", 6), ("dir2", "no", 6),
    ]:
        _read(engine, env, ids[name], "eligible", fit)
        _found(engine, ids[name], days)
    order = [ids[name] for name in ("dir1", "agg2", "agg1", "dir2")]
    assert _order(env, hold=True) == order
    # The two cleared ones that get no place wait, in rank order; dir2 was not cleared.
    settings = load_settings(data_dir=env)
    settings = settings.model_copy(update={
        "gate": settings.gate.model_copy(update={"enabled": True, "seniority_hold": True}),
    })
    ranked = rank_open_postings(
        engine, settings, limit=1, record_surfaced=False,
        output_console=Console(file=StringIO(), width=200),
    )
    assert [p.posting_id for p in ranked.below_cutoff_cleared] == [ids["agg2"], ids["agg1"]]


def test_the_share_and_the_last_hosts_work_inside_one_part() -> None:
    """T489. `N` is new, `B` the backlog. An old direct lead is not lifted over a new one, and a
    new lead on a listed host stays ahead of the backlog."""
    rows = [
        replace(_lead(n, OPEN), part=p)
        for n, p in [("NI", 0), ("NO", 0), ("BO", 3), ("BD", 3)]
    ]
    shared = interleave_direct(rows, lambda r: r.title.endswith("D"), 1.0)
    assert [r.title for r in shared] == ["NI", "NO", "BD", "BO"]
    last = move_last(shared, lambda r: r.title.endswith("I"))
    assert [r.title for r in last] == ["NO", "NI", "BD", "BO"]


def test_a_copy_of_a_waiting_job_is_not_listed_as_a_second_one(env: Path) -> None:
    """T489. agg1 and agg2 are one employer's byte-identical ad for two cities. Both are cleared and
    old, dir1 is new and takes the one slot: one of the two waits, the better ranked."""
    ids = _seed(env)
    engine = get_engine(env)
    with engine.begin() as conn:
        first = conn.execute(
            select(tables.postings).where(tables.postings.c.id == ids["agg1"])
        ).one()
        conn.execute(update(tables.postings).where(tables.postings.c.id == ids["agg2"]).values(
            company_id=first.company_id, content_hash=first.content_hash,
            locations_json=["Austin, TX"],
        ))
        conn.execute(insert(tables.posting_versions).values(
            posting_id=ids["agg2"], content_hash=first.content_hash, body_text=direct_share.STRONG,
            captured_at=utcnow(), capture_reason="revised",
        ))
    for name, days in [("agg1", 60), ("agg2", 60), ("dir1", 1), ("dir2", 60)]:
        _read(engine, env, ids[name], "eligible", "no" if name == "dir2" else "yes")
        _found(engine, ids[name], days)
    settings = load_settings(data_dir=env)
    settings = settings.model_copy(update={
        "gate": settings.gate.model_copy(update={"enabled": True, "seniority_hold": True}),
    })
    ranked = rank_open_postings(
        engine, settings, limit=1, record_surfaced=False,
        output_console=Console(file=StringIO(), width=200),
    )
    assert [p.posting_id for p in ranked.visible] == [ids["dir1"]]
    assert (len(ranked.below_cutoff_cleared), ranked.hidden_duplicate) == (1, 0)
    assert {p.posting_id for p in ranked.below_cutoff_cleared} < {ids["agg1"], ids["agg2"]}
