"""D-498 rule (a): an aggregator lane's copy of a job the employer's own board also carries.

**The shape.** The queue's duplicate rate was 10.1% apply / 12.8% review after T73's ranking cap,
and 71 redundant leads decompose by GROUP MEMBERSHIP: 37 are a lane row beside the employer's own
board, 19 are lanes only, 15 are board-vs-board. The store already groups 45 of the 71 under
`cross_host` and delivers them anyway, because `cross_host` GROUPS and never SUPPRESSES (§3.1) —
the counterexample that ruling protects is Microsoft's four same-title Redmond requisitions.

**What these tests pin.** That the LANE copy is the one removed and never the board copy; that
nothing fires unless a board member of the same group is demonstrably in front of the owner;
that the four same-title board requisitions are untouched; that the removed row is counted in its
own bucket, is NOT recorded `seen`, and comes back through `--include-lane-copy` carrying the id
of the board posting that displaced it.

**What they deliberately do not pin.** That two grouped postings are the same job. Nothing here
makes an identity claim — `cross_host.suppresses` stays False and `core/dedup.py` stays
unreachable from `resolve_duplicates`. This is a delivery-policy read of an existing grouping.

The employer-board test is `companies.provider in PROVIDER_NAMES`, NOT the URL host class, and
one test below exists only to hold that line: the job-apps lane writes the employer's own apply
URL, so `core/host_class.classify_host` reads a lane copy as `ats` and a URL-keyed rule would
elect nothing on the commonest shape there is.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, String, cast, insert, select

from boardwatch.cli import top_cmd
from boardwatch.cli.top_cmd import (
    RankedResults,
    _held_lane_copy_ids,
    is_held_lane_copy,
    rank_open_postings,
)
from boardwatch.core.clock import utcnow
from boardwatch.core.identity_kinds import IDENTITY_ALGORITHM_VERSION
from boardwatch.core.settings import Settings
from boardwatch.store.applications import mark_job_applied
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import (
    delivered_cross_host_keys,
    standing_board_cross_host_keys,
)
from boardwatch.store.ledger_queries import record_disposition
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import save_profile
from boardwatch.store.queue_state import mark_job_reported, mark_job_skipped, skipped_job_ids
from boardwatch.store.tables import (
    artifacts,
    companies,
    jobs,
    posting_identities,
    posting_versions,
    postings,
)

NOW = utcnow()

# (company_slug, provider, display_title, normalized_title, hash, body, cross_host key or None)
Row = tuple[str, str, str, str, str, str, str | None]

GROUP = "acme|backend engineer|austin, tx"


def _board(i: int, *, key: str | None = GROUP, slug: str = "acme") -> Row:
    return (
        slug, "greenhouse", "Backend Engineer", "backend engineer",
        f"board-hash-{i}", f"Employer JD {i}. " + "detail " * (i + 1), key,
    )


def _lane(i: int, *, provider: str = "jobapps", key: str | None = GROUP) -> Row:
    return (
        f"{provider}-acme", provider, "Backend Engineer", "backend engineer",
        f"lane-hash-{i}", f"Aggregator JD {i}. " + "detail " * (i + 2), key,
    )


FILLER: list[Row] = [
    ("beta", "greenhouse", "Backend Engineer", "backend engineer",
     "beta-hash", "Beta JD.", "beta|backend engineer|reno, nv"),
    ("gamma", "greenhouse", "Backend Engineer", "backend engineer",
     "gamma-hash", "Gamma JD.", "gamma|backend engineer|reno, nv"),
]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _seed(data_dir: Path, rows: Sequence[Row]) -> Engine:
    """One open posting per row, `posted_at` descending so the ranking is total.

    The BOARD rows are seeded LAST in each group on purpose where it matters, so a test that
    passes only because the board copy happened to rank first is not possible: `posted_at`
    descends with row order, so a lane row listed first outranks the board row beneath it.
    """
    engine = get_engine(data_dir)
    ensure_schema(engine)
    company_ids: dict[str, int] = {}
    with engine.begin() as conn:
        save_profile(
            conn, text="Backend engineer.", target_titles=[], exclude_titles=[],
            locations=[], remote_only=False, skills=[], taxonomy_version="t",
            resume_max_pages=1,
        )
        for offset, (slug, provider, title, normalized, hashed, body, key) in enumerate(rows):
            if slug not in company_ids:
                company_ids[slug] = int(conn.execute(insert(companies).values(
                    name=slug.replace("-", " ").title(), provider=provider, slug=slug,
                    source="user", watched=True,
                )).inserted_primary_key[0])
            job_id = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
            posting_id = int(insert_posting(conn,
                company_id=company_ids[slug], job_id=job_id,
                provider_posting_id=f"pp-{offset}",
                title=title, normalized_title=normalized,
                locations_json=["Austin, TX"], remote_policy="onsite",
                posted_at=NOW - timedelta(days=offset), first_seen_at=NOW, last_seen_at=NOW,
                status="open", consecutive_missing=0, content_hash=hashed, body_text=body,
            ))
            conn.execute(insert(posting_versions).values(
                posting_id=posting_id, content_hash=hashed, body_text=body,
                captured_at=NOW, capture_reason="new",
            ))
            if key is not None:
                conn.execute(insert(posting_identities).values(
                    posting_id=posting_id, kind="cross_host", identity_key=key,
                    algorithm_version=IDENTITY_ALGORITHM_VERSION, created_at=NOW,
                ))
    return engine


def _rank(data_dir: Path, rows: Sequence[Row], *, limit: int = 10, **kw: bool) -> RankedResults:
    return rank_open_postings(_seed(data_dir, rows), _settings(data_dir), limit=limit, **kw)


def _settings(data_dir: Path) -> Settings:
    return Settings(data_dir=data_dir, config_dir=data_dir)


def _providers(data_dir: Path, results: RankedResults) -> list[str]:
    engine = get_engine(data_dir)
    with engine.connect() as conn:
        by_posting = {
            int(row.id): str(row.provider)
            for row in conn.execute(
                select(postings.c.id, companies.c.provider).join(
                    companies, companies.c.id == postings.c.company_id
                )
            ).all()
        }
    return [by_posting[p.posting_id] for p in results.visible]


def _seen_job_ids(data_dir: Path) -> set[int]:
    from boardwatch.store.tables import job_dispositions

    engine = get_engine(data_dir)
    with engine.connect() as conn:
        return {
            int(row.job_id)
            for row in conn.execute(
                select(job_dispositions.c.job_id).where(
                    job_dispositions.c.disposition == "seen"
                )
            ).all()
        }


# ------------------------------------------------------------------- the rule itself


def test_the_lane_copy_is_removed_and_the_employer_board_copy_survives(env: Path) -> None:
    """The discriminating test, and it asserts WHICH row survived, not just a count.

    The lane row is seeded FIRST, so it outranks the board row — the case an in-loop cap gets
    wrong, because in slate order the lane copy would have taken the allowance and the board
    copy would have been the one displaced.
    """
    results = _rank(env, [_lane(0), _board(1), *FILLER])
    assert _providers(env, results) == ["greenhouse", "greenhouse", "greenhouse"]
    assert results.hidden_lane_copy == 1


def test_a_lane_copy_with_no_board_member_in_its_group_is_delivered(env: Path) -> None:
    """The null control. A lane row, a real group key, and nothing else in its group — delivered.

    Without this, every assertion above would also pass against a rule that simply deleted every
    lane row it saw. **ONE lane row, deliberately**: two of them in one group is rule (b)'s own
    case, pinned separately below, and seeding two here would make this control fail for the
    right reason and stop being a control.
    """
    results = _rank(env, [_lane(0), *FILLER])
    assert results.hidden_lane_copy == 0
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


def test_four_same_title_board_requisitions_are_untouched(env: Path) -> None:
    """Microsoft's four Redmond requisitions: the counterexample §3.1 refuses `cross_host`
    suppression for. All four are EMPLOYER-BOARD rows, so no rule here can look at them.

    Seeded at four DIFFERENT companies sharing one `cross_host` key, because at one company,
    title and city T73's cluster cap fires first at 2 and this test would then pass on a bucket
    that is not the one under test."""
    results = _rank(env, [_board(i, slug=f"acme-{i}") for i in range(4)])
    assert results.hidden_lane_copy == 0
    assert len(results.visible) == 4


def test_a_lane_copy_is_not_recorded_seen_so_it_returns_once_the_board_copy_is_actioned(
    env: Path,
) -> None:
    """The re-entry path, and the reason this quarantine needs no scheduled drain.

    A removed row written `seen` would be suppressed by the ledger on the next run too, and the
    deferral would never end — the drain would close behind the operator.
    """
    engine = _seed(env, [_lane(0), _board(1), *FILLER])
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    with engine.connect() as conn:
        lane_job = int(
            conn.execute(
                select(postings.c.job_id)
                .join(companies, companies.c.id == postings.c.company_id)
                .where(companies.c.provider == "jobapps")
            ).scalar_one()
        )
    assert lane_job not in _seen_job_ids(env)
    assert lane_job not in results.surfaced_job_ids


def test_the_drain_returns_the_row_naming_the_board_posting_that_displaced_it(env: Path) -> None:
    """`--include-lane-copy`. A suppression the operator cannot trace to a row is not auditable."""
    results = _rank(env, [_lane(0), _board(1), *FILLER], include_lane_copy=True)
    assert results.hidden_lane_copy == 0
    (surfaced,) = [p for p in results.visible if p.lane_copy_of is not None]
    board = [p for p in results.visible if p.posting_id != surfaced.posting_id]
    assert surfaced.lane_copy_of in {p.posting_id for p in board}


def test_a_lane_row_in_no_cross_host_group_at_all_is_delivered(env: Path) -> None:
    """No identity row means no group, and an ungrouped row is never removed by a group rule."""
    results = _rank(env, [_lane(0, key=None), _board(1), *FILLER])
    assert results.hidden_lane_copy == 0
    assert "jobapps" in _providers(env, results)


def test_the_removed_row_leaves_the_slate_and_is_counted_where_it_left(env: Path) -> None:
    """The funnel's identity: `considered` == what was surfaced + every drop, each counted where
    the posting actually leaves. The slate SHRINKS rather than refilling — the removed lead is a
    copy of one being delivered, so the day's distinct jobs are unchanged, and refilling would
    mean re-running every cap against a replacement the loop had already ruled out by rank."""
    rows = [_lane(0), _board(1), *FILLER]
    results = _rank(env, rows, limit=10)
    assert results.considered == len(rows)
    assert results.considered == (
        len(results.visible)
        + results.skipped_not_new
        + results.hidden_hard_filter
        + results.hidden_non_swe
        + results.hidden_zero_signal
        + results.hidden_over_seniority
        + results.hidden_ineligible
        + results.hidden_duplicate
        + results.hidden_applied
        + results.hidden_handled
        + results.hidden_slate_cap
        + results.hidden_cluster_cap
        + results.hidden_lane_copy
        + results.hidden_below_cutoff
    )


def test_the_employer_board_test_is_the_company_row_not_the_url_host(env: Path) -> None:
    """The line this rule would quietly lose if it keyed on `classify_host`.

    The job-apps lane writes `url = record.direct_url`, the EMPLOYER's own apply page — so a lane
    copy and a board copy both classify `ats`, `elect_cross_host_survivor` sees two ATS rows,
    calls the choice unforced and returns None. Both copies would then be delivered, which is the
    defect. Seeding both rows with an employer ATS url proves the rule reads the company ROW.
    """
    engine = _seed(env, [_lane(0), _board(1), *FILLER])
    # One employer ATS url per row. A single url on every row would make them one requisition,
    # which D-654 holds on its own and which is not the question here.
    with engine.begin() as conn:
        conn.execute(
            postings.update().values(
                url="https://job-boards.greenhouse.io/acme/jobs/" + cast(postings.c.id, String)
            )
        )
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["greenhouse", "greenhouse", "greenhouse"]


# ------------------------------------------------------- rule (b): a lanes-only group


def test_a_lanes_only_group_keeps_the_highest_ranked_copy(env: Path) -> None:
    """D-498 rule (b). No employer board covers this company at all, so no rule-(a) survivor
    exists — the highest-ranked LANE copy is kept and the rest are deferred.

    `_seed` makes `posted_at` descend with row order and the ranker is recency-dominated, so the
    FIRST-seeded row outranks the others; asserting which id survived is what separates this from
    a rule that merely counted.
    """
    results = _rank(env, [_lane(0), _lane(1, provider="indeed"), _lane(2, provider="linkedin"),
                          *FILLER])
    assert results.hidden_lane_copy == 2
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


def test_rule_b_never_fires_when_a_board_member_is_present(env: Path) -> None:
    """Attribution: with a board member in the group every lane copy is rule (a), and the
    survivor is the BOARD posting — not the highest-ranked lane copy rule (b) would have kept."""
    results = _rank(env, [_lane(0), _lane(1, provider="indeed"), _board(2), *FILLER],
                    include_lane_copy=True)
    surfaced = [p for p in results.visible if p.lane_copy_of is not None]
    assert len(surfaced) == 2
    board_id = next(
        p.posting_id for p in results.visible
        if p.lane_copy_of is None and p.company == "Acme"
    )
    assert {p.lane_copy_of for p in surfaced} == {board_id}


def test_two_lane_rows_in_DIFFERENT_groups_are_both_delivered(env: Path) -> None:
    """The null control for rule (b): same providers, same shape, different `cross_host` key."""
    results = _rank(env, [_lane(0), _lane(1, provider="indeed", key="other|backend engineer|x"),
                          *FILLER])
    assert results.hidden_lane_copy == 0
    assert sorted(_providers(env, results)) == ["greenhouse", "greenhouse", "indeed", "jobapps"]


# ------------------------------------------- retired identity generations (T114)

#: A generation the identity subsystem has retired. `write_identities` writes BESIDE history — the
#: UNIQUE key is (posting_id, kind, algorithm_version) — and `identities reap` is manual-only
#: with no scheduler behind it, so retired rows sit on disk indefinitely. Live population is 0
#: today only because the machine reset rebuilt the store; the version has already moved twice
#: (p6.1 -> p6.2 -> p6.3), so this is a latent reader defect, not an unreachable one.
RETIRED = "p6.1"
assert RETIRED != IDENTITY_ALGORITHM_VERSION  # the fixtures below must actually be stale

#: A second group, for the posting that carries BOTH generations at once.
OTHER_GROUP = "acme|backend developer|austin, tx"


def _identity(engine: Engine, posting_id: int, key: str, version: str) -> None:
    """One `cross_host` row at an EXPLICIT generation.

    The tests below seed their postings with `key=None` and write every identity row by hand,
    because what they pin is the generation the reader selects and `_seed` can express only one
    per run. Insertion ORDER is the caller's, which is what lets a test show that the answer does
    not depend on which row SQLite hands back first.
    """
    with engine.begin() as conn:
        conn.execute(
            insert(posting_identities).values(
                posting_id=posting_id, kind="cross_host", identity_key=key,
                algorithm_version=version, created_at=NOW,
            )
        )


def _posting_id(engine: Engine, slug: str) -> int:
    """By company SLUG, never by provider: `FILLER` is two more `greenhouse` rows, so a
    provider lookup would match three postings and the seed would be ambiguous."""
    with engine.connect() as conn:
        return int(
            conn.execute(
                select(postings.c.id)
                .join(companies, companies.c.id == postings.c.company_id)
                .where(companies.c.slug == slug)
            ).scalars().one()
        )


def _delivered_by_a_PRIOR_run(engine: Engine, posting_id: int) -> int:
    """Put `posting_id` in the STANDING queue the way a previous run leaves it.

    Both halves are required: the artifact is what puts the lead in the queue, and the `built`
    disposition is what stops it ranking again. Without the second the board copy re-ranks, lands
    on the slate, and rule (a)'s ON-SLATE arm answers the question — so the test would pass
    whether or not `standing_board_cross_host_keys` was consulted at all.
    """
    with engine.begin() as conn:
        version_id = int(
            conn.execute(
                posting_versions.select()
                .where(posting_versions.c.posting_id == posting_id)
                .order_by(posting_versions.c.id.desc())
            ).first().id
        )
        conn.execute(insert(artifacts).values(
            posting_version_id=version_id, kind="resume_tailored",
            uri=f"/out/{posting_id}.typ", generator="boardwatch.tailor",
            media_type="text/x-typst", meta_json={}, created_at=NOW, run_id=None,
        ))
        job_id = int(
            conn.execute(postings.select().where(postings.c.id == posting_id)).one().job_id
        )
        record_disposition(
            conn, job_id, disposition="built", reason="lead_built", policy_version="v1", now=NOW,
        )
        return job_id


# -------------------------------------- reader 1: `_suppress_lane_copies`, on-slate


@pytest.mark.parametrize("board_first", [False, True])
def test_a_group_held_only_at_a_RETIRED_generation_suppresses_nothing(
    env: Path, board_first: bool
) -> None:
    """The defect. Both copies carry a `cross_host` key the identity subsystem has RETIRED, so
    no current evidence says these two rows are the same job — and missing current evidence must
    mean no suppression, which is the fail-open direction for a delivery policy.

    Run under both insertion orders because the production read carries no `ORDER BY`: a filter
    that happened to keep the last row seen would pass one order and fail the other.
    """
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    for posting_id in ((board, lane) if board_first else (lane, board)):
        _identity(engine, posting_id, GROUP, RETIRED)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "jobapps" in _providers(env, results)


@pytest.mark.parametrize("board_first", [False, True])
def test_the_control_a_group_held_at_the_CURRENT_generation_still_defers_the_lane_copy(
    env: Path, board_first: bool
) -> None:
    """The control the test above is worthless without: the same shape at the CURRENT generation
    must still defer the lane copy, under either insertion order. Without it, a reader that had
    simply stopped suppressing would look identical."""
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    for posting_id in ((board, lane) if board_first else (lane, board)):
        _identity(engine, posting_id, GROUP, IDENTITY_ALGORITHM_VERSION)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert "jobapps" not in _providers(env, results)


@pytest.mark.parametrize("retired_first", [True, False])
def test_a_retired_key_is_not_matched_against_a_current_one(
    env: Path, retired_first: bool
) -> None:
    """A posting that carries BOTH generations: a retired key matching the board's group, and a
    current key that does not. The current key is the only one that speaks for this posting, so
    the lane row belongs to no group the board is in and must be delivered.

    **This test does NOT go red against the unfiltered read, and that is measured, not assumed.**
    SQLite answers the production select through `sqlite_autoindex_posting_identities_1`
    (posting_id, kind, algorithm_version), so a posting's rows come back in VERSION order and a
    retired generation sorts below the current one — the unfiltered "last row wins" loop
    therefore lands on the current key here by accident of the query plan, under either
    insertion order. What makes the property real is the filter plus that UNIQUE key: together
    they leave exactly one `cross_host` row per posting, so the answer cannot depend on row
    order at all, and no `ORDER BY` is needed to pin it.

    Justified by mutation: drop the version predicate AND read the first row instead of the last
    (`key_of.setdefault`) — the other choice an unordered read permits — and both parameter sets
    fail with `assert 1 == 0`.
    """
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    rows = [(GROUP, RETIRED), (OTHER_GROUP, IDENTITY_ALGORITHM_VERSION)]
    for key, version in rows if retired_first else reversed(rows):
        _identity(engine, lane, key, version)
    _identity(engine, board, GROUP, IDENTITY_ALGORITHM_VERSION)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "jobapps" in _providers(env, results)


def test_rule_b_does_not_group_two_lane_rows_at_a_RETIRED_generation(env: Path) -> None:
    """Rule (b) reads the same `key_of` map, so it inherits the same defect: a lanes-only group
    held only at a retired generation must keep every member, not elect a survivor."""
    engine = _seed(env, [_lane(0, key=None), _lane(1, provider="indeed", key=None), *FILLER])
    for slug in ("jobapps-acme", "indeed-acme"):
        _identity(engine, _posting_id(engine, slug), GROUP, RETIRED)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert sorted(_providers(env, results)) == ["greenhouse", "greenhouse", "indeed", "jobapps"]


# --------------- reader 2: `standing_board_cross_host_keys`, reached from the ranker


def test_a_STANDING_board_copy_at_a_RETIRED_generation_holds_no_slot(env: Path) -> None:
    """Rule (a)'s standing arm. The board copy is in the queue but its only `cross_host` row is
    retired, so nothing current says it covers this lane row — and the lane row is work.

    The lane row is seeded at the CURRENT generation, so the reader under test here is
    `standing_board_cross_host_keys` alone: `_suppress_lane_copies` finds a current key for the
    visible lane row either way, and only the holder set moves.
    """
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    _identity(engine, lane, GROUP, IDENTITY_ALGORITHM_VERSION)
    _identity(engine, board, GROUP, RETIRED)
    _delivered_by_a_PRIOR_run(engine, board)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "jobapps" in _providers(env, results)


def test_the_control_a_STANDING_board_copy_at_the_CURRENT_generation_holds(env: Path) -> None:
    """The control for the test above, and the proof the standing arm is reached at all: the
    board copy never enters `visible` — it carries a live `built` disposition — so the ON-SLATE
    arm cannot be what defers the lane row here."""
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    _identity(engine, lane, GROUP, IDENTITY_ALGORITHM_VERSION)
    _identity(engine, board, GROUP, IDENTITY_ALGORITHM_VERSION)
    _delivered_by_a_PRIOR_run(engine, board)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert "jobapps" not in _providers(env, results)


def test_a_lane_row_at_a_RETIRED_generation_is_not_held_by_a_CURRENT_standing_board_copy(
    env: Path,
) -> None:
    """The mirror image, isolating `_suppress_lane_copies` against a standing holder: the holder
    set is correct and current, and it is the LANE row whose only key is retired. It carries no
    current group, so no group rule can reach it."""
    engine = _seed(env, [_lane(0, key=None), _board(1, key=None), *FILLER])
    lane, board = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "acme")
    _identity(engine, lane, GROUP, RETIRED)
    _identity(engine, board, GROUP, IDENTITY_ALGORITHM_VERSION)
    _delivered_by_a_PRIOR_run(engine, board)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "jobapps" in _providers(env, results)


# ---------------------------- the delivered-twin rule: a copy already went out in an EARLIER run


def _artifact_only(engine: Engine, posting_id: int) -> None:
    """In the queue WITHOUT a `built` row, so the lead ranks again and lands on the slate: the
    shape in which two delivered copies of one group could hold each other."""
    with engine.begin() as conn:
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == posting_id)
            ).first().id
        )
        conn.execute(insert(artifacts).values(
            posting_version_id=version_id, kind="resume_tailored",
            uri=f"/out/{posting_id}.typ", generator="boardwatch.tailor",
            media_type="text/x-typst", meta_json={}, created_at=NOW, run_id=None,
        ))


def test_a_lane_copy_whose_LANE_twin_was_delivered_by_a_prior_run_is_deferred(env: Path) -> None:
    """The defect, measured 2026-09-25: 33 of 578 deliveries were a lane copy of a job another
    lane had delivered in an earlier run. No board member exists, so rule (a) has no holder, and
    rule (b)'s survivor must be on THIS slate — the delivered copy carries `built` and never
    ranks again. Asserting WHICH id displaced it is what ties the drop to this rule."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    delivered = _posting_id(engine, "jobapps-acme")
    _delivered_by_a_PRIOR_run(engine, delivered)
    results = rank_open_postings(engine, _settings(env), limit=10, include_lane_copy=True)
    (copy,) = [p for p in results.visible if p.lane_copy_of is not None]
    assert copy.lane_copy_of == delivered
    assert _providers(env, results).count("indeed") == 1


def test_the_deferred_copy_is_not_recorded_seen(env: Path) -> None:
    """The drain depends on it: a row written `seen` would stay suppressed after its twin closes."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "jobapps-acme"))
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert "indeed" not in _providers(env, results)
    with engine.connect() as conn:
        deferred_job = int(conn.execute(
            postings.select().where(postings.c.id == _posting_id(engine, "indeed-acme"))
        ).one().job_id)
    assert deferred_job not in _seen_job_ids(env)
    assert deferred_job not in results.surfaced_job_ids


def test_an_APPLIED_board_twin_still_holds_its_lane_copy(env: Path) -> None:
    """Nuro: the owner applied to the board copy, rule (a)'s standing arm released the lane copy on
    `applied`, and it was delivered and applied to a second time. A delivered twin holds whether
    or not it was acted on."""
    engine = _seed(env, [_lane(0), _board(1), *FILLER])
    board = _posting_id(engine, "acme")
    _delivered_by_a_PRIOR_run(engine, board)
    with engine.begin() as conn:
        mark_job_applied(conn, posting_id=board, source="test")
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert "jobapps" not in _providers(env, results)


def test_the_drain_a_CLOSED_delivered_twin_releases_the_lane_copy(env: Path) -> None:
    """The control that makes this a deferral rather than a deletion: once the delivered copy's
    requisition is gone, the lane copy may be the live rendering, and it is delivered."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    delivered = _posting_id(engine, "jobapps-acme")
    _delivered_by_a_PRIOR_run(engine, delivered)
    with engine.begin() as conn:
        conn.execute(
            postings.update().where(postings.c.id == delivered).values(status="closed", closed_at=NOW)
        )
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "indeed" in _providers(env, results)


def test_the_drain_a_REPORTED_delivered_twin_releases_the_lane_copy(env: Path) -> None:
    """A reported lead says the delivered copy is wrong, so it no longer vouches for its group."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    job = _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "jobapps-acme"))
    with engine.begin() as conn:
        mark_job_reported(conn, job_id=job, at=NOW)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert "indeed" in _providers(env, results)


def test_two_DELIVERED_lane_copies_on_one_slate_cannot_hold_each_other(env: Path) -> None:
    """The guard: a row that was itself delivered is never dropped by the delivered-twin rule.
    Without it each copy names the other as its holder and BOTH leave the slate; with it the
    group falls to rule (b), which keeps the highest-ranked copy exactly as before."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    for slug in ("jobapps-acme", "indeed-acme"):
        _artifact_only(engine, _posting_id(engine, slug))
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


def test_a_delivered_board_twin_never_defers_another_BOARD_row(env: Path) -> None:
    """Microsoft's four requisitions again, across runs: only LANE rows are ever dropped."""
    engine = _seed(env, [_board(0, slug="acme-0"), _board(1, slug="acme-1"), *FILLER])
    _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "acme-0"))
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 0
    assert _posting_id(engine, "acme-1") in {p.posting_id for p in results.visible}


def test_a_delivered_copy_that_was_REPORTED_and_ranks_again_is_not_held_as_new(env: Path) -> None:
    """Codex r1. A reported job leaves the holder map, and a `ledger reopen` lets it rank again —
    it is still a DELIVERED row, so the delivered-twin rule must not call it new and hide it
    behind its twin. The group then falls to rule (b), which keeps the highest-ranked copy."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    reported_lane = _posting_id(engine, "jobapps-acme")
    for slug in ("jobapps-acme", "indeed-acme"):
        _artifact_only(engine, _posting_id(engine, slug))
    with engine.begin() as conn:
        job = int(conn.execute(postings.select().where(postings.c.id == reported_lane)).one().job_id)
        mark_job_reported(conn, job_id=job, at=NOW)
    results = rank_open_postings(engine, _settings(env), limit=10)
    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


# ------------------------------------------------------------------- held copies take no slot


def test_a_lane_copy_held_by_a_DELIVERED_twin_gives_its_slot_to_the_next_lead(env: Path) -> None:
    """Run 686: 121 of the 150 ranked slots were lane copies dropped AFTER the cutoff, nothing
    refilled them, and 29 leads reached the gate. The held copy ranks first here, so a drop after
    the cutoff leaves one lead of two; deciding it before the cutoff fills both slots."""
    engine = _seed(env, [_lane(0), _lane(1, provider="indeed"), *FILLER])
    _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "jobapps-acme"))
    results = rank_open_postings(engine, _settings(env), limit=2)
    assert [p.posting_id for p in results.visible] == [
        _posting_id(engine, "beta"), _posting_id(engine, "gamma"),
    ]
    assert results.hidden_lane_copy == 1
    assert results.hidden_below_cutoff == 0


def test_a_lane_copy_held_by_a_STANDING_board_copy_gives_its_slot_to_the_next_lead(
    env: Path,
) -> None:
    """The other slate-independent arm, isolated: the lane copy was itself delivered (so the
    delivered-twin rule cannot hold it) and ranks again, and only the standing board copy holds."""
    engine = _seed(env, [_lane(0), _board(1), *FILLER])
    _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "acme"))
    _artifact_only(engine, _posting_id(engine, "jobapps-acme"))
    results = rank_open_postings(engine, _settings(env), limit=2)
    assert [p.posting_id for p in results.visible] == [
        _posting_id(engine, "beta"), _posting_id(engine, "gamma"),
    ]
    assert results.hidden_lane_copy == 1
    assert results.hidden_below_cutoff == 0


# ------------------------------------------------- a copy with no location, and proven twins

LONG_JD = " ".join(f"duty{n} builds the billing service" for n in range(60))


def _acme_lanes(
    env: Path, *, bodies: tuple[str, str], located: tuple[bool, bool], title: str = "Backend Engineer"
) -> Engine:
    """Two lane rows at one employer, `jobapps` ranked first, with no shared `cross_host` key."""
    first, second = _lane(0, key=None), _lane(1, provider="indeed", key=None)
    engine = _seed(env, [
        (*first[:5], bodies[0], None),
        (*second[:2], title, title.lower(), second[4], bodies[1], None),
        *FILLER,
    ])
    with engine.begin() as conn:
        for slug, has_place in zip(("jobapps-acme", "indeed-acme"), located, strict=True):
            conn.execute(companies.update().where(companies.c.slug == slug).values(name="Acme"))
            conn.execute(
                postings.update().where(postings.c.id == _posting_id(engine, slug))
                .values(locations_json=["Austin, TX"] if has_place else [])
            )
    return engine


@pytest.mark.parametrize("located", [(True, False), (False, True), (False, False)])
def test_a_copy_with_no_location_is_held_when_its_text_is_the_same(
    env: Path, located: tuple[bool, bool]
) -> None:
    engine = _acme_lanes(env, bodies=(LONG_JD, LONG_JD + " Apply today."), located=located)

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


@pytest.mark.parametrize(
    ("second_body", "located", "title"),
    [
        (" ".join(f"task{n} runs the search platform" for n in range(60)), (True, False),
         "Backend Engineer"),
        # Two different cities stated: the same text there may be the opening the owner wants.
        (LONG_JD, (True, True), "Backend Engineer"),
        (LONG_JD, (True, False), "Frontend Engineer"),
        ("", (True, False), "Backend Engineer"),
    ],
    ids=["other-text", "two-cities", "other-title", "no-text"],
)
def test_a_copy_with_no_location_is_kept_when_it_is_not_shown_to_be_the_same_job(
    env: Path, second_body: str, located: tuple[bool, bool], title: str
) -> None:
    engine = _acme_lanes(env, bodies=(LONG_JD, second_body), located=located, title=title)
    if located == (True, True):
        _move(engine, "indeed-acme", "Denver, CO")

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 0
    assert "indeed" in _providers(env, results)


def _move(engine: Engine, slug: str, city: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            postings.update().where(postings.c.id == _posting_id(engine, slug))
            .values(locations_json=[city])
        )


def test_the_same_text_in_the_same_city_with_no_shared_key_is_one_job(env: Path) -> None:
    engine = _acme_lanes(env, bodies=(LONG_JD, LONG_JD), located=(True, True))

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["jobapps", "greenhouse", "greenhouse"]


def test_a_copy_with_no_location_is_held_by_a_delivered_one_until_that_one_closes(
    env: Path,
) -> None:
    """Neither side has a `cross_host` key, so no identity read can see the pair."""
    engine = _acme_lanes(env, bodies=(LONG_JD, LONG_JD), located=(False, False))
    delivered = _posting_id(engine, "jobapps-acme")
    _delivered_by_a_PRIOR_run(engine, delivered)

    held = rank_open_postings(engine, _settings(env), limit=1)
    assert held.hidden_lane_copy == 1
    assert _providers(env, held) == ["greenhouse"]  # the held copy gave its slot away

    with engine.begin() as conn:
        conn.execute(
            postings.update().where(postings.c.id == delivered)
            .values(status="closed", closed_at=NOW)
        )
    assert "indeed" in _providers(env, rank_open_postings(engine, _settings(env), limit=10))


def test_a_board_posting_with_no_location_is_never_held(env: Path) -> None:
    engine = _acme_lanes(env, bodies=(LONG_JD, LONG_JD), located=(False, False))
    with engine.begin() as conn:
        conn.execute(
            companies.update().where(companies.c.slug == "indeed-acme").values(provider="lever")
        )

    results = rank_open_postings(engine, _settings(env), limit=10)

    # The lane copy beside it is held by its text, whichever ranked higher; the board one never is.
    assert results.hidden_lane_copy == 1
    assert _providers(env, results) == ["lever", "greenhouse", "greenhouse"]


@pytest.mark.parametrize("delivered", [False, True], ids=["on-slate", "delivered"])
@pytest.mark.parametrize(
    ("first", "second", "hidden"),
    [
        ("Pay: $150,000 to $180,000.", "Pay: $95,000 to $120,000.", 0),
        # An aggregator's rounding, and a range that shares one end, are the same opening.
        ("Pay: $99,400 to $149,200.", "Pay: $99,500 to $149,300.", 1),
        ("Pay: $99,400 to $149,200.", "Pay: $99,400 to $180,000.", 1),
        ("Pay: $150,000 to $180,000.", "Pay is competitive.", 1),
        ("Requires 2+ years of experience.", "Requires 7+ years of experience.", 0),
    ],
    ids=["other-pay", "rounded-pay", "one-end-shared", "pay-unstated", "other-years"],
)
def test_a_twin_proven_to_be_another_opening_holds_nothing(
    env: Path, first: str, second: str, hidden: int, delivered: bool
) -> None:
    rows = [(*_lane(0)[:5], first, GROUP), (*_lane(1, provider="indeed")[:5], second, GROUP)]
    engine = _seed(env, [*rows, *FILLER])
    if delivered:
        _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "jobapps-acme"))

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == hidden
    assert ("indeed" in _providers(env, results)) is (hidden == 0)


@pytest.mark.parametrize(
    ("other_word", "hidden"), [("beta", 0), ("alpha", 1)], ids=["other-text", "same-text"]
)
def test_a_delivered_copy_with_another_long_text_holds_nothing(
    env: Path, other_word: str, hidden: int
) -> None:
    """T567: same company, title and place; only the two texts say whether it is one opening."""
    first, second = (" ".join(f"{word}{i}" for i in range(404)) for word in ("alpha", other_word))
    assert len({tuple(second.split()[i : i + 5]) for i in range(400)}) == 400
    engine = _seed(env, [
        (*_lane(0, provider="linkedin")[:5], first, GROUP),
        (*_lane(1, provider="indeed")[:5], second, GROUP),
        *FILLER,
    ])
    with engine.begin() as conn:
        for slug in ("linkedin-acme", "indeed-acme"):
            conn.execute(companies.update().where(companies.c.slug == slug).values(name="Acme"))
    _delivered_by_a_PRIOR_run(engine, _posting_id(engine, "linkedin-acme"))
    candidate = _posting_id(engine, "indeed-acme")

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == hidden
    assert (candidate in _visible_ids(results)) is (hidden == 0)


def test_two_requisition_numbers_alone_do_not_release_a_twin(env: Path) -> None:
    """D-757: identical text under two requisition ids is one job."""
    engine = _seed(env, [
        (*_lane(0)[:5], LONG_JD, GROUP), (*_lane(1, provider="indeed")[:5], LONG_JD, GROUP), *FILLER,
    ])
    with engine.begin() as conn:
        for slug, req in (("jobapps-acme", 10530257), ("indeed-acme", 10567489)):
            conn.execute(
                postings.update().where(postings.c.id == _posting_id(engine, slug))
                .values(url=f"https://www.amazon.jobs/en/jobs/{req}/engineer")
            )

    assert rank_open_postings(engine, _settings(env), limit=10).hidden_lane_copy == 1


def test_a_twin_proven_different_does_not_hide_a_copy_held_by_its_text(env: Path) -> None:
    """One candidate, two delivered leads: the one sharing its place pays differently, the one with
    no place has its text. The second still holds it."""
    pay = " Pay: $150,000 to $180,000."
    engine = _seed(env, [
        (*_lane(0, provider="adzuna")[:5], "Another team. Pay: $90,000 to $110,000.", GROUP),
        (*_lane(1)[:5], LONG_JD + pay, None),
        (*_lane(2, provider="indeed")[:5], LONG_JD + pay, GROUP),
        *FILLER,
    ])
    with engine.begin() as conn:
        for slug in ("adzuna-acme", "jobapps-acme", "indeed-acme"):
            conn.execute(companies.update().where(companies.c.slug == slug).values(name="Acme"))
        conn.execute(
            postings.update().where(postings.c.id == _posting_id(engine, "jobapps-acme"))
            .values(locations_json=[])
        )
    for slug in ("adzuna-acme", "jobapps-acme"):
        _delivered_by_a_PRIOR_run(engine, _posting_id(engine, slug))

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 1
    assert "indeed" not in _providers(env, results)


# ------------------------------------------------- a copy under ANOTHER employer name (D-802)


def _two_names(
    env: Path, *, second_provider: str = "indeed", cities: tuple[str, str] = ("Austin, TX",) * 2
) -> tuple[Engine, int, int]:
    """One text under two employer names and no shared `cross_host` key; `jobapps` ranks first.
    The second row is a lane copy, or with `second_provider="lever"` the employer's own board."""
    engine = _seed(env, [
        (*_lane(0, key=None)[:5], LONG_JD, None),
        (*_lane(1, provider="indeed", key=None)[:5], LONG_JD, None),
        *FILLER,
    ])
    first, second = _posting_id(engine, "jobapps-acme"), _posting_id(engine, "indeed-acme")
    with engine.begin() as conn:
        conn.execute(
            companies.update().where(companies.c.slug == "jobapps-acme")
            .values(name="Harbor Mutual | HM")
        )
        conn.execute(
            companies.update().where(companies.c.slug == "indeed-acme")
            .values(name="Quill Insurance", provider=second_provider)
        )
    for slug, city in zip(("jobapps-acme", "indeed-acme"), cities, strict=True):
        _move(engine, slug, city)
    return engine, first, second


def _visible_ids(results: RankedResults) -> list[int]:
    return [p.posting_id for p in results.visible]


def test_a_higher_ranked_copy_under_another_name_holds_the_lower_one(env: Path) -> None:
    engine, first, second = _two_names(env)

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 1
    assert first in _visible_ids(results)
    assert second not in _visible_ids(results)


def test_a_lower_ranked_board_posting_holds_the_copy_under_another_name(env: Path) -> None:
    engine, lane, board = _two_names(env, second_provider="lever")

    # Not recorded: a `seen` board row would not be on the second slate.
    results = rank_open_postings(engine, _settings(env), limit=10, record_surfaced=False)

    assert results.hidden_lane_copy == 1
    assert board in _visible_ids(results)
    assert lane not in _visible_ids(results)

    drained = rank_open_postings(engine, _settings(env), limit=10, include_lane_copy=True)
    assert {p.posting_id: p.lane_copy_of for p in drained.visible}[lane] == board


@pytest.mark.parametrize("second_provider", ["indeed", "lever"])
def test_the_same_text_under_two_names_in_two_cities_keeps_both(
    env: Path, second_provider: str
) -> None:
    engine, first, second = _two_names(
        env, second_provider=second_provider, cities=("Austin, TX", "Denver, CO")
    )

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 0
    assert {first, second} <= set(_visible_ids(results))


@pytest.mark.parametrize("delivered_provider", ["indeed", "lever"])
def test_a_delivered_posting_under_another_name_holds_the_copy_until_it_closes(
    env: Path, delivered_provider: str
) -> None:
    engine, copy, delivered = _two_names(env, second_provider=delivered_provider)
    _delivered_by_a_PRIOR_run(engine, delivered)

    held = rank_open_postings(engine, _settings(env), limit=10)
    assert held.hidden_lane_copy == 1
    assert copy not in _visible_ids(held)

    with engine.begin() as conn:
        conn.execute(
            postings.update().where(postings.c.id == delivered)
            .values(status="closed", closed_at=NOW)
        )
    released = rank_open_postings(engine, _settings(env), limit=10)
    assert released.hidden_lane_copy == 0
    assert copy in _visible_ids(released)


def test_two_delivered_copies_under_two_names_do_not_hold_each_other(env: Path) -> None:
    """Neither names a place, so neither has a `cross_host` key."""
    engine, first, second = _two_names(env)
    for slug in ("jobapps-acme", "indeed-acme"):
        with engine.begin() as conn:
            conn.execute(
                postings.update().where(postings.c.id == _posting_id(engine, slug))
                .values(locations_json=[])
            )
    _artifact_only(engine, first)
    _artifact_only(engine, second)

    results = rank_open_postings(engine, _settings(env), limit=10)

    # The higher-ranked copy stays. The lower one may be held by it, as a copy kept on this slate.
    assert first in _visible_ids(results)


def test_a_board_posting_under_another_name_is_never_dropped(env: Path) -> None:
    engine, delivered, board = _two_names(env, second_provider="lever")
    _delivered_by_a_PRIOR_run(engine, delivered)

    results = rank_open_postings(engine, _settings(env), limit=10)

    assert results.hidden_lane_copy == 0
    assert board in _visible_ids(results)


# ------------------------------------------- one lead asked about alone (T558, T573)


def _whole_store(conn: Connection) -> set[int]:
    """Every lane posting the ranker holds before it cuts the slate."""
    keys, delivered = delivered_cross_host_keys(conn)
    return _held_lane_copy_ids(
        conn,
        standing_board_keys=standing_board_cross_host_keys(conn, skipped=set(skipped_job_ids(conn))),
        delivered_keys=keys, delivered_ids=delivered,
    )


def test_one_posting_asked_about_alone_gets_the_answer_it_has_among_all(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivery barrier asks about one lead from the lead's own keys, the ranker about all at
    once. Each group below is one way to be held, or one reason not to be."""
    rows: list[Row] = []
    slugs: list[str] = []

    def add(slug: str, provider: str, key: str | None, text: str = LONG_JD) -> str:
        rows.append((slug, provider, "Backend Engineer", "backend engineer", f"h-{slug}", text, key))
        slugs.append(slug)
        return slug

    delivered: list[str] = []
    held: set[str] = set()

    def group(
        name: str, provider: str, *, holds: bool, texts: tuple[str, str] = (LONG_JD, LONG_JD)
    ) -> tuple[str, str]:
        """A delivered posting and a lane copy of it under one `cross_host` key."""
        delivered.append(add(f"{name}-sent", provider, f"{name}|key", texts[0]))
        copy = add(f"{name}-copy", "indeed", f"{name}|key", texts[1])
        if holds:
            held.add(copy)
        return delivered[-1], copy

    group("lane", "linkedin", holds=True)
    # A second copy under one key: asked about the first, the check must leave this one alone.
    held.add(add("lane-copy-2", "dice", "lane|key"))
    group("board", "greenhouse", holds=True)
    group("other-job", "linkedin", holds=False, texts=(
        LONG_JD + " Pay: $100,000 - $120,000.", LONG_JD + " Pay: $150,000 - $170,000."))
    closed, _ = group("closed", "linkedin", holds=False)
    reported, _ = group("reported", "linkedin", holds=False)
    applied, _ = group("applied", "linkedin", holds=True)
    skipped, _ = group("skipped", "greenhouse", holds=True)
    # An artifact that is not a tailored résumé is no delivery.
    drafted, _ = group("drafted", "linkedin", holds=False)
    # Delivered itself: another delivered copy does not hold it, a standing board posting does.
    delivered.append(group("both", "linkedin", holds=False)[1])
    delivered.append(group("both-board", "greenhouse", holds=True)[1])
    delivered.append(group("both-skipped", "greenhouse", holds=False)[1])
    # No key at all: the company, the title and the text decide, where one side names no place.
    for name, holds in (("unplaced", True), ("unplaced-text", False), ("placed", False)):
        delivered.append(add(f"{name}-sent", "linkedin", None))
        copy = add(f"{name}-copy", "indeed", None, LONG_JD if holds else "Another job. " * 90)
        if holds:
            held.add(copy)
    add("alone", "indeed", "alone|key")
    add("never-sent-a", "indeed", "never|key")
    add("never-sent-b", "dice", "never|key")

    engine = _seed(env, rows)
    ids = {slug: _posting_id(engine, slug) for slug in slugs}
    for slug in delivered:
        _artifact_only(engine, ids[slug])
    with engine.begin() as conn:
        job = {slug: int(conn.execute(select(postings.c.job_id).where(
            postings.c.id == pid)).scalar_one()) for slug, pid in ids.items()}
        mark_job_reported(conn, job_id=job[reported], at=NOW)
        mark_job_skipped(conn, job_id=job[skipped], at=NOW)
        mark_job_skipped(conn, job_id=job["both-skipped-sent"], at=NOW)
        mark_job_applied(conn, posting_id=ids[applied], source="user")
        conn.execute(postings.update().where(postings.c.id == ids[closed]).values(status="closed"))
        conn.execute(artifacts.update().where(artifacts.c.uri == f"/out/{ids[drafted]}.typ")
                     .values(kind="resume_master"))
        for name in ("unplaced", "unplaced-text", "placed"):
            pair = [ids[f"{name}-sent"], ids[f"{name}-copy"]]
            conn.execute(companies.update().where(companies.c.id.in_(
                select(postings.c.company_id).where(postings.c.id.in_(pair)))).values(name=name))
            if name != "placed":
                conn.execute(postings.update().where(postings.c.id == pair[0])
                             .values(locations_json=[]))

    want = {ids[slug] for slug in held}
    with engine.connect() as conn:
        assert _whole_store(conn) == want
        compared: list[set[int]] = []
        real = top_cmd.evidence_for
        monkeypatch.setattr(
            top_cmd, "evidence_for",
            lambda conn, pairs: compared.append(set(pairs)) or real(conn, pairs),
        )
        alone = set()
        for pid in ids.values():
            compared.clear()
            if is_held_lane_copy(conn, pid):
                alone.add(pid)
            assert set().union(*compared) <= {pid}  # and no other copy was compared
    assert alone == want
