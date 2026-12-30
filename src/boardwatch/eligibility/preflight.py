"""Eligibility preflight: evaluate every OPEN posting's current version that has no
evaluation at the current engine version yet, in ONE set-oriented pass.

This mirrors extract/preflight.py: a single anti-join finds the pending work (never an
N+1 existence probe per posting), then the writes run in batches with a commit per batch
so a crash between batches leaves a consistent, resumable state. A NULL profile row is a
no-op rather than an error, because `top` calls preflight before its own NoProfileError
check, so preflight cannot be the thing that raises there.

No module-level string collection lives here (R9 scopes this module): the engine kind and
status literals sit inside the query builders, and the digested-module names come from the
engine helper, not a constant.

This is also where the lane-body precondition BITES (D-406). `lanes/base.py::lane_snapshot`
states the contract — a lane body must be the employer's own text — and this module is the seam
that enforces it, because this is the exact moment a stored body BECOMES an eligibility input.
Enforcing at `scan/apply.py` instead was rejected for two reasons: it would not cover the nine
bodies already in the store without a corpus-wide backfill, and refusing at ingest has no drain
at all — a posting that was never written cannot re-enter.

Nothing in this module is digested (`engine.digested_modules()` is catalog/detect/resolve/
engine), so the quarantine does NOT move `engine_version()` and owes no ledger drain.
"""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path

from rich.console import Console
from sqlalchemy import Connection, Engine, select

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings
from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.engine import (
    ENGINE_KIND,
    EvaluationResult,
    engine_version,
    evaluate,
)
from boardwatch.eligibility.facts import Facts, Policy, parse_facts, parse_policy
from boardwatch.eligibility.hashing import build_identity, verify_identity
from boardwatch.eligibility.posting_country import (
    countries_of,
    current_open_version,
    reversion_moved_postings,
)
from boardwatch.eligibility.resolve import declared_fields
from boardwatch.pipeline.progress import StageProgress
from boardwatch.rank.role_taxonomy import declared_field, load_role_taxonomy
from boardwatch.store.eligibility import (
    DeterministicEvaluation,
    record_deterministic_evaluations,
)
from boardwatch.store.quarantine_queries import drain_quarantine, sweep_bodies
from boardwatch.store.queries import (
    ensure_run,
    finish_run,
    get_profile,
)
from boardwatch.store.run_funnel_queries import TAILORED_KIND
from boardwatch.store.tables import (
    artifacts,
    eligibility_evaluations,
    eligibility_inputs,
    posting_versions,
    postings,
)

BATCH_SIZE = 200
# Below this many pending postings the pool costs more than it saves: a spawn-mode child pays
# an interpreter start plus a catalog parse before it evaluates anything. Chosen above every
# fixture in the suite so the tests keep taking the serial path unless they ask for the other
# one, and a caller that wants the parallel path in a small run passes its own.
PARALLEL_THRESHOLD = 500
# Postings per worker task: one posting each made the hand-off between processes a visible share.
TASK_SIZE = 10
TASKS_AHEAD_PER_WORKER = 6
# Bodies read per query while evaluating. A re-key has every open posting pending, and holding all
# their bodies at once was several GB of the stage's peak memory.
BODY_READ_SIZE = 1000

# (posting version id, the countries the posting's location names)
_Pending = tuple[int, frozenset[str]]
# (posting version id, body, the countries the posting's location names)
_Posting = tuple[int, str, frozenset[str]]


@dataclass
class EligibilityStats:
    evaluated: int = 0
    skipped_no_profile: bool = False
    # The identity this run computed, so a caller (top) can read verdicts for the same profile
    # without loading the catalog a second time. None when there is no profile.
    profile_hash: str | None = None
    rules_hash: str | None = None
    # The run these evaluations were attributed to. None when nothing was evaluated, because
    # a stage that judged nothing mints no run.
    run_id: int | None = None
    # Bodies withheld from the rules this call because they are an aggregator's page text
    # rather than the employer's (D-406), and bodies the drain let back in. Counted, never
    # dropped in silence: a suppression that cannot be listed is a leak, not a filter.
    quarantined: int = 0
    released: int = 0


def _pending(
    engine: Engine, profile_hash: str, rules_hash: str,
    first_seen_since: datetime | None = None,
) -> list[_Pending]:
    """Current versions of OPEN postings with no evaluation for the CURRENT input identity, as
    (version id, the countries the posting's location names), the DELIVERED ones first.

    Delivered first (T488) because a changed rule leaves every lead without a verdict, and a lead
    without one is off the apply list: in id order the list was empty until the whole corpus had
    been read again, half an hour of work, of which the delivered leads are the first two minutes.

    Never the bodies: sorting them with the ids cost more than the read itself, and `_with_bodies`
    reads them as they are needed.

    ONE query, an anti-join, mirroring extract/preflight.py:63-81. The `newer` correlated
    EXISTS restricts to each posting's newest version exactly as current_posting_versions
    does; the `evaluated` correlated EXISTS excludes anything already done at this engine
    version FOR THIS profile+rules identity, so a rerun after a crash resumes rather than
    repeats, while a corrected fact or policy (a new profile_hash/rules_hash) makes every
    posting pending again and re-keys the ledger, which is the whole point of D-P2-14.
    """
    evaluated = (
        select(eligibility_evaluations.c.id)
        .join(
            eligibility_inputs,
            eligibility_evaluations.c.input_id == eligibility_inputs.c.id,
        )
        .where(
            eligibility_inputs.c.posting_version_id == posting_versions.c.id,
            eligibility_inputs.c.profile_hash == profile_hash,
            eligibility_inputs.c.rules_hash == rules_hash,
            eligibility_evaluations.c.engine_kind == ENGINE_KIND,
            eligibility_evaluations.c.engine_version == engine_version(),
        )
        .exists()
    )
    # By posting, not by version: the résumé may name an older text of the same ad.
    tailored = posting_versions.alias("pv_tailored")
    delivered = postings.c.id.in_(
        select(tailored.c.posting_id)
        .join(artifacts, artifacts.c.posting_version_id == tailored.c.id)
        .where(artifacts.c.kind == TAILORED_KIND)
    )
    stmt = (
        select(posting_versions.c.id, postings.c.locations_json)
        .join(postings, posting_versions.c.posting_id == postings.c.id)
        .where(current_open_version(first_seen_since), ~evaluated)
        .order_by(delivered.desc(), posting_versions.c.id)
    )
    with engine.connect() as conn:
        return [
            (int(row.id), countries_of(row.locations_json))
            for row in conn.execute(stmt).all()
        ]


def _with_bodies(engine: Engine, pending: Sequence[_Pending]) -> Iterator[_Posting]:
    """Each pending posting with its body, in order, read BODY_READ_SIZE at a time.

    A stored version's body never changes, so reading it after the pending scan reads the same text.
    Each read closes its connection before yielding: a read transaction held open across the
    caller's writes would stop SQLite from checkpointing the WAL."""
    for start in range(0, len(pending), BODY_READ_SIZE):
        chunk = pending[start : start + BODY_READ_SIZE]
        stmt = select(posting_versions.c.id, posting_versions.c.body_text).where(
            posting_versions.c.id.in_([version_id for version_id, _countries in chunk])
        )
        with engine.connect() as conn:
            bodies = {int(row.id): str(row.body_text) for row in conn.execute(stmt)}
        for version_id, countries in chunk:
            yield version_id, bodies[version_id], countries


def engine_facts(raw: object, config_dir: Path) -> Facts:
    """The stored facts as the engine, the identity and the gate read them (D-586, T208).

    `career_field` is the role taxonomy's `field`, never the stored fact: one source for the
    user's field, so the ranker's field gates and the engine's field-tier families cannot
    disagree. No taxonomy leaves it None and the field-tier families abstain on
    `missing_profile_field:career_field` — no fallback to the stored value, no default. A field
    the catalog's closed `career_fields` does not declare is carried as written, and the engine
    (`field_applicability`, authoritative) abstains on it with the same reason: refusing it here
    would fail every command for a second tenant whose gathered field the bundled catalog lacks.

    Every reader of `eligibility_facts_json` that feeds an evaluation, a hash or the judge
    goes through this; only the paths that write the column back read it raw (`parse_facts`).
    """
    field = declared_field(load_role_taxonomy(config_dir))
    return parse_facts(raw).model_copy(update={"career_field": field})


def _identity_hashes(
    facts: Facts,
    policy: Policy,
    catalog: RulesCatalog,
    fields: Mapping[str, tuple[str, ...]],
) -> tuple[str, str]:
    """(profile_hash, rules_hash) for a profile, policy and catalog, without a posting.

    Both hashes are posting-independent, so this one pair selects the current-input
    evaluations across every posting. The sentinel posting id feeds build_identity only to
    reuse its snapshot logic; the fingerprint it also produces is discarded here.
    """
    identity = build_identity(
        posting_version_id=0,
        facts=facts,
        policy=policy,
        catalog=catalog,
        declared_fields=fields,
    )
    return identity.profile_hash, identity.rules_hash


def current_identity(
    conn: Connection, settings: Settings, *, catalog: RulesCatalog | None = None
) -> tuple[str, str] | None:
    """The live profile's (profile_hash, rules_hash), or None when there is no profile.

    The read paths (top's verdict flags, `eligibility summary`, the `show` audit) call this
    so they select the evaluation the CURRENT profile produced, not merely any evaluation at
    the current engine version. Without it a corrected fact leaves a stale verdict on screen.

    `catalog`, when given, is reused instead of loaded again — a caller that also needs the
    catalog for a second, identity-independent read (the delivery queue's gate read, T171) loads
    it once and passes the same object here rather than paying for it twice.
    """
    profile_row = get_profile(conn)
    if profile_row is None:
        return None
    facts = engine_facts(profile_row.eligibility_facts_json, settings.config_dir)
    policy = parse_policy(profile_row.eligibility_policy_json)
    if catalog is None:
        catalog = load_rules(settings.config_dir)
    return _identity_hashes(facts, policy, catalog, declared_fields())


def current_judge_inputs(conn: Connection, settings: Settings) -> tuple[Facts | None, str]:
    """The live profile's facts and `target_seniority_band`, or `(None, "any")` when there is no
    profile — for the gate reads keyed on the judge's inputs rather than on the identity (T152,
    T161, T188b). With no profile every such read finds nothing, so the band is never consulted."""
    profile_row = get_profile(conn)
    if profile_row is None:
        return None, "any"
    return (
        engine_facts(profile_row.eligibility_facts_json, settings.config_dir),
        profile_row.target_seniority_band,
    )


# Rebuilt per child process by `_init_worker`, never pickled: a RulesCatalog carries every
# compiled pattern, and shipping one per posting would cost more than the evaluation it feeds.
_WORKER_INPUTS: tuple[Facts, Policy, RulesCatalog] | None = None


def _init_worker(
    config_dir: Path,
    facts_raw: object,
    policy_raw: object,
    profile_hash: str,
    rules_hash: str,
    version: str,
) -> None:
    """Rebuild the evaluation inputs inside a child, and REFUSE a different identity.

    Only picklable values cross the boundary: the config dir and the profile's two stored
    JSON payloads, parsed here with the same two parsers the parent used.

    The identity check is not defensive. `rules.yaml` is read from disk at child start, and
    the digested modules are read from disk by `engine_version()`, so a child can load a
    different catalog or a different engine than the parent hashed — an editable install
    whose branch moves mid-run is the live way that happens. The parent attributes every row
    to the identity IT computed, so the mismatch would persist rows under an identity nothing
    evaluated under, and the four eligibility tables carry BEFORE UPDATE/DELETE RAISE(ABORT)
    triggers: such a row can only ever be superseded, never corrected. Raising here breaks
    the pool and aborts the stage, which is the recoverable direction. There is deliberately
    no serial fallback: it would turn this into a run that looks successful.
    """
    global _WORKER_INPUTS
    facts = engine_facts(facts_raw, config_dir)
    policy = parse_policy(policy_raw)
    catalog = load_rules(config_dir)
    got_profile, got_rules = _identity_hashes(facts, policy, catalog, declared_fields())
    got = (got_profile, got_rules, engine_version())
    if got != (profile_hash, rules_hash, version):
        raise RuntimeError(
            "eligibility worker loaded a different input identity than the parent hashed: "
            f"{got} != {(profile_hash, rules_hash, version)}"
        )
    _WORKER_INPUTS = (facts, policy, catalog)


def _evaluate_in_worker(task: Sequence[_Posting]) -> list[EvaluationResult]:
    """One task's verdicts, in a child and in its order. Returns the RESULTS only.

    Not the InputIdentity: it carries `rules_snapshot` and `profile_snapshot`, so returning
    it would pickle a catalog snapshot back per posting. `build_identity` stays in the parent,
    where it is cheap — the two snapshots are posting-independent and only the fingerprint
    digest changes per row.
    """
    if _WORKER_INPUTS is None:  # the initializer runs before any task; narrowing for mypy
        raise RuntimeError("eligibility worker ran before its initializer")
    facts, policy, catalog = _WORKER_INPUTS
    return [
        evaluate(body_text, facts, policy, catalog, countries)
        for _version_id, body_text, countries in task
    ]


def _evaluated_ahead(
    pool: ProcessPoolExecutor, with_bodies: Iterable[_Posting], workers: int
) -> Iterator[EvaluationResult]:
    """Every pending posting's result, in order, evaluated AHEAD of the caller's writes.

    The writes are serial and in the parent. Evaluating a batch, then writing it, left every worker
    idle for the write and waiting on the batch's slowest posting; here the next tasks are already
    running. The window bounds how many results wait in memory."""
    source = iter(with_bodies)
    tasks = iter(lambda: list(islice(source, TASK_SIZE)), [])
    window = deque(
        pool.submit(_evaluate_in_worker, task)
        for task in islice(tasks, workers * TASKS_AHEAD_PER_WORKER)
    )
    while window:
        yield from window.popleft().result()
        if (task := next(tasks, None)) is not None:
            window.append(pool.submit(_evaluate_in_worker, task))


def run_eligibility(
    engine: Engine,
    settings: Settings,
    console: Console | None = None,
    *,
    progress_console: Console | None = None,
    run_id: int | None = None,
    workers: int | None = None,
    parallel_threshold: int = PARALLEL_THRESHOLD,
    first_seen_since: datetime | None = None,
) -> EligibilityStats:
    """Judge every posting pending under the current profile+rules identity.

    `run_id` attributes the evaluations to the pipeline run that produced them. When the
    caller has none — `top`, `export`, `stats` and `eligibility run` all trigger this as a
    preflight side-effect — one is minted, but ONLY once there is pending work. A preflight
    that finds nothing to judge writes no run row, so a `runs` table stays a ledger of runs
    that did something rather than a log of every `top` invocation.

    `evaluate` is ~94% of this stage and is pure CPU inside `re`, which holds the GIL, so a
    big backlog is spread over PROCESSES. `workers` and `parallel_threshold` are parameters
    rather than Settings fields: neither is a user preference, and a Settings field would add
    four registration sites for a number only this function reads.
    """
    console = console or Console()

    # THE DRAIN AND THE SWEEP, both BEFORE the profile check, because neither depends on a
    # profile: an install with no profile still acquires bodies, and a body that is not the
    # employer's own text is not the employer's own text whoever is running.
    #
    # The drain runs FIRST so a body it releases is swept and judged by this same pass — that is
    # what makes it a drain running on both sides of the gate. The sweep then judges every
    # CURRENT body that the current detector has not seen, which is deliberately wider than
    # `_pending`: a body already evaluated under the live identity is invisible to `_pending`
    # forever, so a precondition scoped to pending work could never reach the nine live foreign
    # bodies (measured: 0 of 9 pending) nor apply an edited catalog to anything already judged.
    #
    # CADENCE, stated narrowly because the wider claim was false. This is every invocation that
    # reaches `run_eligibility`: `eligibility run`, `top`, `export`, `stats`, and a pipeline run
    # that gets as far as the ranker. A pipeline run does NOT always get there — `pipeline/
    # runner.py` returns early on a systemic scan outage and again on a projection refusal, both
    # above the ranker call — so "every pipeline run" would be wrong. What is true is that no
    # eligibility verdict is produced by any path that has not first run this.
    now = utcnow()
    with engine.begin() as conn:
        released = drain_quarantine(conn, now=now)
        withheld = sweep_bodies(conn, now=now, run_id=run_id, first_seen_since=first_seen_since)

    with engine.connect() as conn:
        profile_row = get_profile(conn)
    if profile_row is None:
        return EligibilityStats(
            evaluated=0, skipped_no_profile=True, quarantined=withheld, released=released
        )

    # The identity of the current profile+rules is needed before the pending scan, because a
    # posting is pending unless it already has an evaluation FOR THIS identity (not merely at
    # this engine version). That is what makes a corrected fact re-evaluate. The catalog parse
    # this costs runs on every top invocation, but the pending scan itself stays one query.
    facts = engine_facts(profile_row.eligibility_facts_json, settings.config_dir)
    policy = parse_policy(profile_row.eligibility_policy_json)
    catalog = load_rules(settings.config_dir)
    fields = declared_fields()
    profile_hash, rules_hash = _identity_hashes(facts, policy, catalog, fields)

    # Before the pending read, so a posting that moved country is judged again in this same pass.
    with engine.begin() as conn:
        reversion_moved_postings(
            conn, profile_hash=profile_hash, rules_hash=rules_hash, now=now,
            first_seen_since=first_seen_since,
        )
    pending = _pending(engine, profile_hash, rules_hash, first_seen_since)
    stats = EligibilityStats(
        profile_hash=profile_hash,
        rules_hash=rules_hash,
        quarantined=withheld,
        released=released,
    )
    if withheld:
        console.print(
            f"withheld {withheld} body(ies) from the rules: not the employer's own text"
        )
    if not pending:
        return stats

    console.print(f"evaluating eligibility for {len(pending)} postings…")
    progress = StageProgress("eligibility", len(pending), console=progress_console)
    owns_run = run_id is None
    run_id = ensure_run(engine, run_id)
    stats.run_id = run_id
    # ONE pool for the whole stage, outside the chunk loop: a pool per 200-row chunk would
    # start `workers` interpreters and reparse the catalog in each of them ~570 times over a
    # 114k backlog, which costs more than the evaluation it parallelises.
    count = (os.cpu_count() or 1) if workers is None else workers
    pool = (
        ProcessPoolExecutor(
            max_workers=min(count, len(pending)),
            initializer=_init_worker,
            initargs=(
                settings.config_dir,
                profile_row.eligibility_facts_json,
                profile_row.eligibility_policy_json,
                profile_hash,
                rules_hash,
                engine_version(),
            ),
        )
        if count > 1 and len(pending) >= parallel_threshold
        else None
    )
    with_bodies = _with_bodies(engine, pending)
    evaluated = (
        _evaluated_ahead(pool, with_bodies, count)
        if pool is not None
        else (
            evaluate(body_text, facts, policy, catalog, countries)
            for _id, body_text, countries in with_bodies
        )
    )
    try:
        for chunk_start in range(0, len(pending), BATCH_SIZE):
            chunk = pending[chunk_start : chunk_start + BATCH_SIZE]
            results = list(islice(evaluated, len(chunk)))
            # The write stays SERIAL and in the parent: one commit per batch, so a crash
            # between batches leaves a consistent, resumable state exactly as before.
            items = []
            for (posting_version_id, _countries), result in zip(chunk, results, strict=True):
                identity = build_identity(
                    posting_version_id=posting_version_id,
                    facts=facts,
                    policy=policy,
                    catalog=catalog,
                    declared_fields=fields,
                )
                verify_identity(identity, posting_version_id=posting_version_id)
                items.append(
                    DeterministicEvaluation(
                        posting_version_id=posting_version_id,
                        input_fingerprint=identity.input_fingerprint,
                        verdict=result.verdict,  # type: ignore[arg-type]
                        requirements=result.requirements,
                    )
                )
            with engine.begin() as conn:
                record_deterministic_evaluations(
                    conn,
                    profile_hash=identity.profile_hash,
                    profile_snapshot=identity.profile_snapshot,
                    rules_hash=identity.rules_hash,
                    rules_snapshot=identity.rules_snapshot,
                    engine_version=engine_version(),
                    items=items,
                    run_id=run_id,
                )
            stats.evaluated += len(items)
            progress.advance(len(chunk))  # parent-side, after the batch committed
    finally:
        if pool is not None:
            # `cancel_futures`: a failed write must not wait for the tasks already queued ahead.
            pool.shutdown(cancel_futures=True)
    progress.finish()
    if owns_run:
        # A run minted here spans only this stage, so it is complete the moment the last
        # batch commits. A run passed in belongs to the pipeline, which finishes it.
        finish_run(engine, run_id)
    return stats
