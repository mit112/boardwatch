"""Store-side counts for the per-run funnel artifact (PROGRAM.md §3.P0.1).

Every number here is read back out of the STORE, independently of the in-memory
`PipelineSummary` the pipeline hands back. That separation is the whole point:
`CLAUDE.md` — *"A component's self-report is not verification. Count the deliverable
through a different path than the one that produced it."* The funnel writer compares the
two and records any disagreement rather than picking a winner.

**`no_current_evaluation` is its own sweep — a `NOT IN` subquery — never
`open_postings - evaluated`.**
A reconciliation between numbers where one was computed by subtracting the others cannot ever
fail, and an assertion that cannot fail is the defect this repo has now been burned by four
times. That makes `corpus_reconciles` the one identity here that a database state can break.

The attribution buckets and the verdict split are a different matter and are NOT presented as
evidence: both are SQL partitions of the very subquery `evaluated` counts, so their sums equal
it by construction. Their VALUES carry the signal; the funnel marks those two stages `derived`
so no reader mistakes their balance for verification.

No import from `boardwatch.eligibility` — the engine kind and version are parameters. The
eligibility layer reads and writes the store; the reverse dependency would invert the
layering (see `queries.save_eligibility`, which states the same rule).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, Select, case, distinct, func, literal, select, tuple_

from boardwatch.core.dedup import resolve_duplicates
from boardwatch.core.identity_kinds import (
    IDENTITY_ALGORITHM_VERSION,
    IDENTITY_KINDS,
    SUPPRESSING_KINDS,
)
from boardwatch.core.lineage import meta_probe_key
from boardwatch.store.application_destinations import effective_apply_url
from boardwatch.store.applications import APPLIED_STATUSES
from boardwatch.store.identity_queries import (
    identities_complete,
    load_identities,
    load_identity_inputs,
)
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import body_is_empty
from boardwatch.store.tables import (
    applications,
    artifacts,
    board_scans,
    companies,
    eligibility_evaluations,
    eligibility_inputs,
    posting_events,
    posting_identities,
    posting_versions,
    postings,
)

# The Tier A résumé artifact the pipeline's tailor stage writes, one per lead.
TAILORED_KIND = "resume_tailored"

# Attribution buckets. `unattributed` is kept apart from `prior_run` because a NULL run_id
# means exactly one thing (D-019) — the row predates run attribution — and folding it into
# either neighbour would destroy the only evidence that the population is not growing.
THIS_RUN = "judged_this_run"
PRIOR_RUN = "cache_hit_prior_run"
UNATTRIBUTED = "cache_hit_unattributed"


@dataclass(frozen=True)
class CorpusCounts:
    """The open-posting corpus, split by what the store says happened to each posting.

    `open_postings` is the funnel's head. Note it is NOT `ScanSummary.postings_seen`:
    `postings_seen` counts postings a board LISTED this run (an unchanged board returns 304
    and lists none), while this counts every open posting in the store. They are different
    populations, so chaining one into the other would be arithmetic that is wrong on every
    run with an unchanged board or a `--no-scan`.
    """

    open_postings: int
    evaluated: int
    no_current_evaluation: int
    by_verdict: Mapping[str, int]
    judged_this_run: int
    cache_hit_prior_run: int
    cache_hit_unattributed: int

    @property
    def corpus_reconciles(self) -> bool:
        """Every open posting either has a current-identity evaluation or does not.

        The ONLY genuinely falsifiable identity in this dataclass, because
        `no_current_evaluation` is its own NOT EXISTS sweep over a different table
        expression (a NOT IN subquery). `judged_this_run + cache_hit_* == evaluated` and
        `sum(by_verdict) == evaluated` are deliberately NOT offered as properties: both are
        partitions of the very subquery `evaluated` counts, so they hold for every possible
        database state. Shipping them as `*_reconciles` would be shipping two assertions that
        cannot fail, which is the defect this repo keeps rediscovering. The funnel labels
        those two stages `derived` instead.
        """
        return self.open_postings == self.evaluated + self.no_current_evaluation


def _current_identity_evaluations(
    *, profile_hash: str, rules_hash: str, engine_kind: str, engine_version: str
) -> Select[tuple[int, int, str, int | None]]:
    """(posting_id, company_id, verdict, run_id) for each OPEN posting's CURRENT evaluation.

    At most one row per open posting: `input_fingerprint` is unique per (posting version,
    profile, rules) and `uq_eligibility_deterministic` is unique per (input, engine_version)
    — but only `WHERE engine_kind = 'deterministic'`, it is a PARTIAL index. The engine_kind
    filter is therefore load-bearing, not decorative: without it the un-deduped LLM lane
    would contribute extra rows and inflate every count in this module.
    """
    newest = posting_versions.alias("pv_newer")
    newer = (
        select(newest.c.id)
        .where(
            newest.c.posting_id == posting_versions.c.posting_id,
            tuple_(newest.c.captured_at, newest.c.id)
            > tuple_(posting_versions.c.captured_at, posting_versions.c.id),
        )
        .exists()
    )
    return (
        select(
            postings.c.id.label("posting_id"),
            # Carried here so a caller grouping by company reads no posting row (~150 s) to get it.
            postings.c.company_id,
            eligibility_evaluations.c.verdict,
            eligibility_evaluations.c.run_id,
        )
        .select_from(postings)
        .join(posting_versions, posting_versions.c.posting_id == postings.c.id)
        .join(eligibility_inputs, eligibility_inputs.c.posting_version_id == posting_versions.c.id)
        .join(
            eligibility_evaluations,
            eligibility_evaluations.c.input_id == eligibility_inputs.c.id,
        )
        .where(
            postings.c.status == "open",
            ~newer,
            eligibility_inputs.c.profile_hash == profile_hash,
            eligibility_inputs.c.rules_hash == rules_hash,
            eligibility_evaluations.c.engine_kind == engine_kind,
            eligibility_evaluations.c.engine_version == engine_version,
        )
    )


def count_open_postings(conn: Connection) -> int:
    return int(
        conn.execute(
            select(func.count()).select_from(postings).where(postings.c.status == "open")
        ).scalar_one()
    )


def count_stub_postings(conn: Connection) -> int:
    """Open postings whose JD body is empty after trimming — the stub-rate numerator (P0 item 6).

    Denominated over `count_open_postings`, so the two share the corpus head. `body_text` is
    NOT NULL, so a stub is a whitespace-only body, not a missing row. The predicate itself is
    `queries.body_is_empty` — shared with the ranking surfaces, which fail the zero-signal rule
    OPEN on exactly the postings this instrument counts, so the two can never disagree about
    which body is empty."""
    return sum(count_stub_postings_by_company(conn).values())


def count_stub_postings_by_company(conn: Connection) -> dict[int, int]:
    """Open stub postings per company — the per-source numerator (spec §4.4).

    Sources ARE company_id in this schema (see SourceOutcome's docstring), so a per-company
    count is a per-source count. Every company with an open posting appears, at 0 if it has
    no stubs: this counter is instrumented, so 0 is a measurement, and an absent key would
    read as "not measured" — the same distinction D-022/D-023 draw for the funnel's own
    stages, where `reconciled` returns `None` when unmeasured, "so an uninstrumented stage
    is excluded from the gate rather than silently passing it" (D-023).

    The two-arg `trim` names the strip set explicitly, exactly as `count_stub_postings`
    does: SQLite's one-arg `trim` removes spaces ONLY, so a body of tabs or newlines would
    otherwise pass as non-empty.
    """
    rows = conn.execute(
        select(
            postings.c.company_id,
            func.sum(
                case((body_is_empty(), 1), else_=0)
            ),
        )
        .where(postings.c.status == "open")
        .group_by(postings.c.company_id)
    ).all()
    return {int(company_id): int(stubs or 0) for company_id, stubs in rows}


def count_corpus(
    conn: Connection,
    *,
    profile_hash: str,
    rules_hash: str,
    engine_kind: str,
    engine_version: str,
    run_id: int,
) -> CorpusCounts:
    """Five independent sweeps of the corpus, so the three reconciliations can genuinely fail."""
    base = _current_identity_evaluations(
        profile_hash=profile_hash,
        rules_hash=rules_hash,
        engine_kind=engine_kind,
        engine_version=engine_version,
    )
    evaluated_sub = base.subquery()

    open_postings = count_open_postings(conn)

    evaluated = int(
        conn.execute(select(func.count()).select_from(evaluated_sub)).scalar_one()
    )

    # Its own sweep (a NOT IN subquery), not open_postings - evaluated. A posting lands here when it
    # has no version row at all, or its current version has never been judged under this
    # profile+rules identity — a corrected fact makes the whole corpus land here again.
    judged_ids = select(evaluated_sub.c.posting_id)
    no_current_evaluation = int(
        conn.execute(
            select(func.count())
            .select_from(postings)
            .where(postings.c.status == "open", postings.c.id.not_in(judged_ids))
        ).scalar_one()
    )

    by_verdict = {
        str(row[0]): int(row[1])
        for row in conn.execute(
            select(evaluated_sub.c.verdict, func.count()).group_by(evaluated_sub.c.verdict)
        ).all()
    }

    # The stage D-016 exists for. Without run_id, "judged during this run" and "already on
    # file" are the same number, which is precisely the indistinguishability the column was
    # added to prevent. NULL is its own bucket and is never folded into either neighbour.
    bucket = case(
        (evaluated_sub.c.run_id == run_id, literal(THIS_RUN)),
        (evaluated_sub.c.run_id.is_(None), literal(UNATTRIBUTED)),
        else_=literal(PRIOR_RUN),
    )
    attribution = {
        str(row[0]): int(row[1])
        for row in conn.execute(
            select(bucket.label("bucket"), func.count()).group_by(bucket)
        ).all()
    }

    return CorpusCounts(
        open_postings=open_postings,
        evaluated=evaluated,
        no_current_evaluation=no_current_evaluation,
        by_verdict=by_verdict,
        judged_this_run=attribution.get(THIS_RUN, 0),
        cache_hit_prior_run=attribution.get(PRIOR_RUN, 0),
        cache_hit_unattributed=attribution.get(UNATTRIBUTED, 0),
    )


def posting_ids_judged_this_run(
    conn: Connection,
    *,
    profile_hash: str,
    rules_hash: str,
    engine_kind: str,
    engine_version: str,
    run_id: int,
) -> set[int]:
    """Open postings whose CURRENT-identity evaluation is a CANDIDATE verdict (`eligible` OR
    `uncertain`) AND was judged by THIS run — the id-returning form of
    `count_candidate_judged_this_run`. Shares `_current_identity_evaluations` so the count and the
    set cannot drift; the count now delegates here (P3 item 5 / B5)."""
    sub = _current_identity_evaluations(
        profile_hash=profile_hash,
        rules_hash=rules_hash,
        engine_kind=engine_kind,
        engine_version=engine_version,
    ).subquery()
    rows = conn.execute(
        select(sub.c.posting_id).where(
            sub.c.verdict.in_(("eligible", "uncertain")), sub.c.run_id == run_id
        )
    ).scalars().all()
    return set(rows)


def count_candidate_judged_this_run(
    conn: Connection,
    *,
    profile_hash: str,
    rules_hash: str,
    engine_kind: str,
    engine_version: str,
    run_id: int,
) -> int:
    """Open postings whose CURRENT-identity evaluation is a CANDIDATE verdict (`eligible` OR
    `uncertain`) AND was itself judged by THIS run (`run_id` attribution) — the P3 item 5 (B5)
    zero-output guard's predicate. Delegates to `posting_ids_judged_this_run` so the count and the
    id set cannot drift.

    `uncertain` counts, not only `eligible`: an `uncertain` posting can become a lead exactly like
    an `eligible` one, where an `ineligible` one cannot, and
    a run that judged new candidate work yet produced 0 leads is the silent empty day this
    guard exists to catch regardless of which of the two verdicts the candidate carries. This
    also keeps the guard's coverage intact now that a body firing no family abstains to
    `uncertain` rather than clearing to `eligible` by silence (D-250): the same normal posting
    that used to count as `eligible` still counts, under its corrected verdict.

    NOT "the ranker hides only `ineligible`" — that was this docstring's earlier claim and it is
    false (D-282). `cli/top_cmd.py` also hides `hidden_hard_filter`, `hidden_non_swe`,
    `hidden_zero_signal`, `hidden_over_seniority` and `hidden_duplicate`, so a posting counted
    here can still be withheld. This count is RUN-scoped and those buckets are CORPUS-scoped —
    which is why the
    zero-output guard reasons over `posting_ids_judged_this_run` and the ranker's RUN-scoped
    twin counters (`hidden_*_this_run`), not over these corpus-scoped buckets directly. The
    guard is armed, not dormant: see `pipeline/runner.py::_zero_output_guard`.

    Deliberately run_id-attributed rather than a cross-run "handled ledger": a steady-state day
    where every candidate posting is a cache hit from a PRIOR run has this count at 0 and is
    honest (nothing NEW happened this run), which is exactly what dissolves the reviewer's
    false-alarm concern without inventing a second identity path. Reuses
    `_current_identity_evaluations` — the same subquery `count_corpus` partitions — rather than
    a new one, per CLAUDE.md's closed-catalog default.
    """
    return len(
        posting_ids_judged_this_run(
            conn,
            profile_hash=profile_hash,
            rules_hash=rules_hash,
            engine_kind=engine_kind,
            engine_version=engine_version,
            run_id=run_id,
        )
    )


def count_unattributed_evaluations(conn: Connection) -> int:
    """Evaluations carrying no run at all, across the WHOLE store.

    Reported as its own top-level number and never folded into a run's counts. Per D-019 it
    can only shrink: every write path in `src/` now mints a run rather than writing NULL, so
    a growth in this number between two runs means a NULL leaked back in.
    """
    return int(
        conn.execute(
            select(func.count())
            .select_from(eligibility_evaluations)
            .where(eligibility_evaluations.c.run_id.is_(None))
        ).scalar_one()
    )


@dataclass(frozen=True)
class TailoredArtifactCounts:
    """What the artifacts table says this run produced, read back independently.

    `with_pdf` is NOT a row count. `artifacts.uri` stores the `.tex` path whether or not a
    PDF was ever compiled, so a `resume_tailored` row can exist with no PDF — that is D-006's
    silent degrade, and reading `COUNT(*)` here would report it as a delivered lead. Whether
    the PDF compiled lives only in `meta_json.typst_pdf_built`.
    """

    rows: int
    with_pdf: int


def count_tailored_artifacts(conn: Connection, run_id: int) -> TailoredArtifactCounts:
    pdf_built = func.json_extract(artifacts.c.meta_json, "$.typst_pdf_built")
    row = conn.execute(
        select(
            func.count(),
            # SQLite's json1 yields integer 1/0 for a JSON boolean; count the truthy ones.
            func.coalesce(func.sum(case((pdf_built == 1, 1), else_=0)), 0),
        ).where(artifacts.c.run_id == run_id, artifacts.c.kind == TAILORED_KIND)
    ).one()
    return TailoredArtifactCounts(rows=int(row[0]), with_pdf=int(row[1]))


def delivered_apply_urls(conn: Connection, posting_ids: Sequence[int]) -> dict[int, str | None]:
    """posting_id -> the link the ranker routed by, read afresh for the delivered leads.

    A primary-key lookup per delivered lead (at most the slate), not a scan: the direct-share
    delivered count is recounted from the stored links, a path that shares nothing with the
    ranking-time classification the attribution used. `effective_apply_url` is the ranker's own
    expression for the link.
    """
    urls: dict[int, str | None] = {}
    for chunk in id_chunks(posting_ids):
        for row in conn.execute(
            select(postings.c.id, effective_apply_url()).where(postings.c.id.in_(chunk))
        ):
            urls[int(row[0])] = row[1]
    return urls


def count_projected_tailored_artifacts(conn: Connection, run_id: int) -> int:
    """This run's `resume_tailored` rows whose master was PROJECTED, not authored (P5a).

    The predicate is the PRESENCE of the lineage, not its value: `ResumeSourceLineage.as_meta()`
    writes every field under a `projection_` prefix, so the probed key exists on exactly the rows
    `run_tailor` was handed a lineage for. Testing presence rather than restating the literal
    `"projection"` here keeps this check from carrying its own copy of the emitter's constant —
    and the KEY is derived from the emitter too (`meta_probe_key`), not spelled out, so renaming
    the field it names moves this probe with it instead of silently matching nothing.

    Counted apart from `count_tailored_artifacts` above rather than by widening it: the funnel
    compares this against the leads the pipeline believed it projected, and a run where the
    lineage silently stopped being written would leave the row count identical while this one
    drops — the failure a plain row count cannot see.
    """
    lineage = func.json_extract(artifacts.c.meta_json, f"$.{meta_probe_key()}")
    return int(
        conn.execute(
            select(func.count()).where(
                artifacts.c.run_id == run_id,
                artifacts.c.kind == TAILORED_KIND,
                lineage.is_not(None),
            )
        ).scalar_one()
    )


@dataclass(frozen=True)
class LaneCaptureCounts:
    """The store's own account of what the lanes landed this run (T191).

    `first_captures` is, per lane, how many of the companies that lane ADMITTED the store shows
    as first captured in this run BY THAT LANE: a `board_scans` row with `scan_kind='lane'` for
    the run naming the lane, no `board_scans` row in any earlier run, and at least one posting
    whose `new` event carries this run. The two exclusions split first captures from overwrites
    — a company re-applied from an earlier run, and a lane board that landed no posting, added no
    reach. `scan_rows` is every `scan_kind='lane'` row for the run, across all lanes: a company
    two lanes touched legitimately has two rows.

    `attributed_by_row` is False when any of the run's lane rows names no lane (written before
    T199's column). Such a run is attributed by admission alone, so a company two lanes admitted
    and one landed is credited to both — the report says so rather than passing it off as the
    row-attributed count.
    """

    first_captures: Mapping[str, int]
    scan_rows: int
    attributed_by_row: bool


def count_lane_captures(
    conn: Connection, run_id: int, admitted: Mapping[str, Sequence[tuple[str, str]]]
) -> LaneCaptureCounts:
    """Recount each lane's new reach from the store, never from the lane's result.

    Keyed on `admitted` (the companies the cap approved BEFORE any body was fetched), not on
    `persisted_new`: the lane derives `persisted_new` by intersecting admissions with its own
    snapshots, and this has to reach the store without going through that intersection. A
    company counts for a lane only when the lane both admitted it and wrote its captured row —
    stricter than either alone. Slugs compare case-folded, as `stored_slug` resolves a lane's
    spelling to the stored row.
    """
    # "No row in an earlier run" as each company's first run, grouped once. As a correlated
    # NOT EXISTS it scanned the whole table per lane row, since no index leads on `company_id`:
    # 47-63 s for run 2927's 6,235 lane rows over 811,819 scans, against 0.3 s grouped.
    first_run = (
        select(
            board_scans.c.company_id.label("company_id"),
            func.min(board_scans.c.run_id).label("run_id"),
        )
        .group_by(board_scans.c.company_id)
        .subquery("first_run")
    )
    new_posting = (
        select(posting_events.c.id)
        .join(postings, postings.c.id == posting_events.c.posting_id)
        .where(
            postings.c.company_id == companies.c.id,
            posting_events.c.run_id == run_id,
            posting_events.c.kind == "new",
        )
        .exists()
    )
    captured_rows = conn.execute(
        select(companies.c.provider, companies.c.slug, board_scans.c.lane)
        .join(board_scans, board_scans.c.company_id == companies.c.id)
        .join(first_run, first_run.c.company_id == companies.c.id)
        .where(
            board_scans.c.run_id == run_id,
            board_scans.c.scan_kind == "lane",
            first_run.c.run_id >= run_id,
            new_posting,
        )
        .distinct()
    ).all()
    scan_rows, unnamed_rows = conn.execute(
        select(func.count(), func.count().filter(board_scans.c.lane.is_(None))).where(
            board_scans.c.run_id == run_id, board_scans.c.scan_kind == "lane"
        )
    ).one()
    attributed_by_row = unnamed_rows == 0
    captured: dict[str | None, set[tuple[str, str]]] = {}
    for provider, slug, lane in captured_rows:
        # A pre-migration run keys every capture under None, so every lane reads the whole set.
        captured.setdefault(lane if attributed_by_row else None, set()).add(
            (provider, slug.casefold())
        )
    return LaneCaptureCounts(
        first_captures={
            lane: len(
                {(p, s.casefold()) for p, s in keys}
                & captured.get(lane if attributed_by_row else None, set())
            )
            for lane, keys in admitted.items()
        },
        scan_rows=int(scan_rows),
        attributed_by_row=attributed_by_row,
    )


@dataclass(frozen=True)
class Provenance:
    """The board a posting came from, and where the posting says the job is.

    Gate P0 requires the board per lead, from the artifact alone; D-323 requires the location
    for the same reason, since the hard US gate is the one gate whose failure is a lead the
    user cannot legally take. `locations` is `None` — never `()` — when the posting names no
    place: see `_lead_locations`.
    """

    provider: str
    board_slug: str
    company_source: str
    locations: tuple[str, ...] | None


def _lead_locations(stored: object) -> tuple[str, ...] | None:
    """`postings.locations_json` as the funnel reports it, or None when it names no place.

    The column is nullable, a board may publish `[]`, and a board may publish blank strings.
    All three mean the same thing and all three are `None` here, never `()`: `()` serialises to
    `[]`, which claims the board published a list and it was empty. Same discipline as
    `delivery_queries._location`, which this deliberately mirrors rather than reuses — that one
    renders a display string and would flatten several locations into one, and the gate's input
    is the SEGMENTS, not their rendering.
    """
    if not isinstance(stored, list):
        return None
    named = tuple(str(item) for item in stored if str(item).strip())
    return named or None


def lead_provenance(conn: Connection, posting_ids: list[int]) -> dict[int, Provenance]:
    """posting_id -> the watched board that produced it and the places it named, in ONE query.

    The location is read here rather than in a second pass so it cannot disagree with the board
    beside it in the same artifact row.
    """
    if not posting_ids:
        return {}
    rows = conn.execute(
        select(
            postings.c.id,
            companies.c.provider,
            companies.c.slug,
            companies.c.source,
            postings.c.locations_json,
        )
        .join(companies, postings.c.company_id == companies.c.id)
        .where(postings.c.id.in_(posting_ids))
    ).all()
    return {
        int(row[0]): Provenance(
            provider=str(row[1]),
            board_slug=str(row[2]),
            company_source=str(row[3]),
            locations=_lead_locations(row[4]),
        )
        for row in rows
    }


def built_resume_texts(conn: Connection, posting_ids: list[int]) -> dict[int, str]:
    """posting_id -> the text its newest tailored résumé was built on, where one names a version.

    A review-lane stub (`pending_tailor`) renders no résumé, so it is not a build (T310)."""
    stmt = (
        select(
            posting_versions.c.posting_id, posting_versions.c.body_text, artifacts.c.meta_json
        )
        .join(artifacts, artifacts.c.posting_version_id == posting_versions.c.id)
        .where(artifacts.c.kind == TAILORED_KIND)
        # Ascending, so the newest résumé is the one the dict keeps.
        .order_by(artifacts.c.created_at, artifacts.c.id)
    )
    return {
        int(row.posting_id): str(row.body_text)
        for chunk in id_chunks(posting_ids)
        for row in conn.execute(stmt.where(posting_versions.c.posting_id.in_(chunk))).all()
        if not (isinstance(row.meta_json, dict) and row.meta_json.get("pending_tailor"))
    }


def stub_only_posting_ids(conn: Connection, posting_ids: list[int]) -> set[int]:
    """Which of `posting_ids` hold a review-lane stub (`pending_tailor`) and no résumé build.

    A posting with no artifact at all is not one: nothing says it was never built."""
    stmt = (
        select(posting_versions.c.posting_id, artifacts.c.meta_json)
        .join(artifacts, artifacts.c.posting_version_id == posting_versions.c.id)
        .where(artifacts.c.kind == TAILORED_KIND)
    )
    stubbed: set[int] = set()
    built: set[int] = set()
    for chunk in id_chunks(posting_ids):
        for row in conn.execute(stmt.where(posting_versions.c.posting_id.in_(chunk))):
            stub = isinstance(row.meta_json, dict) and row.meta_json.get("pending_tailor")
            (stubbed if stub else built).add(int(row.posting_id))
    return stubbed - built


# Audit-only kinds whose collisions are worth reporting as an UPPER BOUND. `exact_provider`
# is deliberately absent: `postings` enforces UNIQUE(company_id, provider_posting_id), so its
# collision count is 0 for every possible database state. Emitting that 0 beside four measured
# ones would dress a structural impossibility as a measurement — the same reason `assisted`
# reports None rather than 0.
_BOUNDED_KINDS: tuple[str, ...] = tuple(
    spec.name
    for spec in IDENTITY_KINDS
    if not spec.suppresses and spec.name != "exact_provider"
)


@dataclass(frozen=True)
class DedupSweep:
    """The corpus-wide duplicate sweep, run ONCE per funnel and read by two consumers.

    Extracted so the funnel's `dedup` stage and the per-source `unique` column come from the
    same pass. Running it twice would double a sweep that already reads every open posting.

    **Every count is `None` when identities are not complete, never 0.** The gate is
    `identities_complete`, not `if identities:` — a partial backfill produces a number that
    measures the backfill rather than the corpus, and an `IDENTITY_ALGORITHM_VERSION` bump
    empties the current-version rows, which must read as "unmeasured this run" and not as
    "no duplicates". `suppressed_by_company` stays an empty mapping in that state and its
    consumer keys `unique` off `complete`, so an absent company is never read as a zero.

    `suppressing_groups`/`suppressing_redundant` count what the SUPPRESSING kinds' keys
    collide on — `redundant` is members minus groups, i.e. the most suppression could
    possibly remove. It is an upper bound on `suppressed`, not a restatement of it:
    `core/dedup._verify_quad` re-compares the underlying strings and refuses a stale key, so
    the difference between the two is the verifier's refusals and is worth seeing.

    `candidate_redundant` is the audit-only kinds' redundancy, per kind, and is a CANDIDATE
    UPPER BOUND in the D-327 sense — `company_title_location` spans genuinely different jobs
    (hand-adjudicated 2026-08-28: 6 true duplicates in a 30-group sample), nothing in it is
    suppressed, and it must never be folded into `suppressed` or presented as a duplicate
    count. A kind with no colliding group gets a measured 0; a kind that cannot collide at
    all is absent (see `_BOUNDED_KINDS`).
    """

    complete: bool
    entered: int | None
    suppressed: int | None
    suppressing_groups: int | None
    suppressing_redundant: int | None
    candidate_redundant: Mapping[str, int] | None
    suppressed_by_company: Mapping[int, int]


def _redundancy_by_kind(conn: Connection) -> dict[str, tuple[int, int]]:
    """kind -> (groups of >=2 open postings, redundant members) at the current version."""
    grouped = (
        select(
            posting_identities.c.kind.label("kind"),
            posting_identities.c.identity_key.label("identity_key"),
            func.count().label("members"),
        )
        .select_from(
            posting_identities.join(postings, posting_identities.c.posting_id == postings.c.id)
        )
        .where(
            postings.c.status == "open",
            posting_identities.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
        )
        .group_by(posting_identities.c.kind, posting_identities.c.identity_key)
        .having(func.count() >= 2)
        .subquery()
    )
    rows = conn.execute(
        select(
            grouped.c.kind,
            func.count(),
            func.sum(grouped.c.members - 1),
        ).group_by(grouped.c.kind)
    ).all()
    return {str(row[0]): (int(row[1]), int(row[2])) for row in rows}


def _colliding_open_posting_ids(conn: Connection) -> list[int]:
    """Open postings sharing a SUPPRESSING kind's key with at least one other open posting.

    This is the set `resolve_duplicates` can act on and nothing else: it groups by identity
    key and skips every group with fewer than two members, so a posting outside this set can
    neither be suppressed nor be the survivor of anything. Restricting the sweep's inputs to
    it is what keeps `body_text` — the largest column in the schema, 503 MB across the open
    corpus on 2026-08-28 — out of a read that would otherwise materialise all of it for a
    ~4% slice that can actually collide.

    Driven by `SUPPRESSING_KINDS`, never by the literal `exact_quad`. Enabling a second
    suppressing kind is a one-line catalog edit, and a hardcoded kind here would silently
    narrow the sweep's input below what `resolve_duplicates` iterates — suppressions would
    quietly stop happening, in the direction that looks like a healthy corpus.
    """
    kinds = [spec.name for spec in SUPPRESSING_KINDS]
    other = posting_identities.alias("other")
    other_posting = postings.alias("other_posting")
    colliding_keys = (
        select(other.c.kind, other.c.identity_key)
        .select_from(other.join(other_posting, other.c.posting_id == other_posting.c.id))
        .where(
            other_posting.c.status == "open",
            other.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
            other.c.kind.in_(kinds),
        )
        .group_by(other.c.kind, other.c.identity_key)
        .having(func.count() >= 2)
    )
    # A row-value IN, not a join on the grouped keys: with no ANALYZE stats SQLite would walk every
    # identity first and ask each about the group (241 s on the measured store, against 3.7).
    stmt = (
        select(distinct(posting_identities.c.posting_id))
        .select_from(
            posting_identities.join(postings, posting_identities.c.posting_id == postings.c.id)
        )
        .where(
            postings.c.status == "open",
            posting_identities.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
            posting_identities.c.kind.in_(kinds),
            tuple_(posting_identities.c.kind, posting_identities.c.identity_key).in_(
                colliding_keys
            ),
        )
    )
    return [int(row[0]) for row in conn.execute(stmt).all()]


def sweep_duplicates(conn: Connection) -> DedupSweep:
    """Group the open corpus by identity and resolve which postings are suppressed.

    Gated on completeness, not on existence: a number computed over a partial backfill is not
    a measurement, and `if identities:` cannot tell the two apart. A version bump empties the
    current-version rows, closes this gate, and degrades every count here to None — which is
    the honest report (design §6.1).

    The sweep loads bodies only for the postings that share a suppressing key with another
    open posting. That is not an approximation: `resolve_duplicates` drops every group of
    fewer than two members, so the suppression set over the restricted rows is identical to
    the one over the whole corpus. What changes is peak memory — 503 MB of `body_text` for a
    1.33 GB peak RSS, measured on 2026-08-28, for a sweep whose CPU cost was 2.39 s of a
    115-minute run. The cost was never time.
    """
    if not identities_complete(conn):
        return DedupSweep(
            complete=False,
            entered=None,
            suppressed=None,
            suppressing_groups=None,
            suppressing_redundant=None,
            candidate_redundant=None,
            suppressed_by_company={},
        )
    redundancy = _redundancy_by_kind(conn)
    colliding = _colliding_open_posting_ids(conn)
    rows = load_identity_inputs(conn, colliding)
    company_by_posting = {r.posting_id: r.company_id for r in rows}
    by_company: dict[int, int] = {}
    for suppression in resolve_duplicates(rows, load_identities(conn, colliding)):
        company_id = company_by_posting[suppression.posting_id]
        by_company[company_id] = by_company.get(company_id, 0) + 1
    return DedupSweep(
        complete=True,
        entered=count_open_postings(conn),
        suppressed=sum(by_company.values()),
        suppressing_groups=sum(redundancy.get(spec.name, (0, 0))[0] for spec in SUPPRESSING_KINDS),
        suppressing_redundant=sum(
            redundancy.get(spec.name, (0, 0))[1] for spec in SUPPRESSING_KINDS
        ),
        # A kind with no colliding group gets 0 — we counted and found none, which is a
        # measurement. Kinds that cannot collide are absent instead; see `_BOUNDED_KINDS`.
        candidate_redundant={
            kind: redundancy.get(kind, (0, 0))[1] for kind in _BOUNDED_KINDS
        },
        suppressed_by_company=by_company,
    )


@dataclass(frozen=True)
class SourceOutcome:
    """One watched board's outcomes this run — PROGRAM.md §3.P0 item 3.

    `open_postings` is the denominator, and it is deliberately NOT `postings_seen` per board.
    D-022: a board that answered 304 listed nothing this run and would show a denominator of
    zero while still owning hundreds of open postings the funnel judged.

    Both are dedup-attribution quantities. `unique` counts this source's surviving open
    postings; `assisted` counts its suppressed postings whose survivor belongs to a
    *different* company_id — it credits a source that arrived second for a posting another
    source won. They are deliberately NOT a partition: a posting suppressed in favour of a
    survivor from the same source is counted in neither, and `unique + assisted ==
    open_postings` is not an invariant — do not "fix" it into one.

    **`unique` is measured only when identities are COMPLETE.** Every open posting must
    carry a row at the current IDENTITY_ALGORITHM_VERSION. A number computed over a partial
    backfill is not a measurement, and an existence check (`if identities:`) cannot tell the
    two apart. A version bump therefore degrades `unique` to None until a re-backfill, which
    is the honest report.

    **`assisted` is not instrumented at all, and reports None — never 0.** The only kind
    permitted to suppress is `exact_quad`, which is keyed on company_id; sources ARE
    company_id, so no suppression this build can produce crosses a source boundary. There is
    no mechanism that could count one. Reporting 0 would assert "we looked and no source
    arrived second" — the naive attribution D-022/D-023 record as having nearly cost
    job-apps a working adapter. It becomes measurable when an aggregator posting can be
    dereferenced to exact requisition evidence.

    **`stubs` is instrumented and reports 0, unlike `assisted`, which reports `None`
    because no mechanism could count one** — that distinction is the whole point of the
    field: an open posting with an empty body is directly countable per company, so a
    company with none gets a measured 0, never an absence.
    """

    provider: str
    board_slug: str
    company_source: str
    open_postings: int
    eligible: int
    leads: int
    applied: int
    stubs: int
    unique: int | None = None
    assisted: int | None = None

    @property
    def board(self) -> str:
        return f"{self.provider}:{self.board_slug}"


def count_by_source(
    conn: Connection,
    *,
    identity: tuple[str, str] | None,
    engine_kind: str,
    engine_version: str,
    run_id: int,
    posting_ids: list[int],
    dedup: DedupSweep,
) -> tuple[SourceOutcome, ...]:
    """Per-board outcomes, as five independent sweeps merged on company id, plus the
    corpus-wide duplicate sweep passed in.

    `dedup` is a PARAMETER rather than a sixth sweep run here, because the funnel's `dedup`
    stage reports the same pass. Running it twice would double a read over the whole open
    corpus to answer one question in two places, and — worse — let the stage and the `unique`
    column disagree about a corpus that changed between them.

    Separate sweeps rather than one joined query because `artifacts` and `applications` are both
    many-per-posting in principle: folding them into a single GROUP BY would fan out and
    multiply the open-posting denominator by rows that have nothing to do with it.

    **`sum(per_source) == funnel total` is NOT generally a falsifiable check, and this docstring
    used to claim it was.** Every sweep here groups by `postings.company_id` — a NOT NULL column
    behind an enforced foreign key. `companies` is joined nowhere in the counting; it is read
    once, at the end, for display labels. So grouping by board cannot lose or duplicate a
    posting, and a per-board total compared against the same set the funnel already counted
    agrees for every possible database state. A per-board `eligible` total was shipped on that
    reasoning and deleted for it (D-028); do not reinstate it, or an `open_postings` equivalent,
    on the belief that the board grouping makes it independent.

    Only `leads` is worth comparing, and only because its two sides are shaped differently: a
    row count of artifacts against a distinct-posting count resolved through `posting_versions`.
    """
    open_by_company: dict[int, int] = {
        int(row[0]): int(row[1])
        for row in conn.execute(
            select(postings.c.company_id, func.count())
            .where(postings.c.status == "open")
            .group_by(postings.c.company_id)
        ).all()
    }

    # Same open-posting universe as open_by_company, so every key here is already a key
    # there — no separate entry in the company_ids union is needed for this sweep.
    stub_by_company = count_stub_postings_by_company(conn)

    eligible_by_company: dict[int, int] = {}
    if identity is not None:
        profile_hash, rules_hash = identity
        judged = _current_identity_evaluations(
            profile_hash=profile_hash,
            rules_hash=rules_hash,
            engine_kind=engine_kind,
            engine_version=engine_version,
        ).subquery()
        eligible_by_company = {
            int(row[0]): int(row[1])
            for row in conn.execute(
                select(judged.c.company_id, func.count())
                .where(judged.c.verdict == "eligible")
                .group_by(judged.c.company_id)
            ).all()
        }

    # artifacts carries no posting_id — only posting_version_id — so the board a lead came
    # from is reachable only through its version. An artifact whose posting_version_id is NULL
    # is attributable to no board and is what the leads reconciliation exists to surface.
    leads_by_company: dict[int, int] = {
        int(row[0]): int(row[1])
        for row in conn.execute(
            select(postings.c.company_id, func.count(func.distinct(postings.c.id)))
            .select_from(artifacts)
            .join(posting_versions, posting_versions.c.id == artifacts.c.posting_version_id)
            .join(postings, postings.c.id == posting_versions.c.posting_id)
            .where(artifacts.c.run_id == run_id, artifacts.c.kind == TAILORED_KIND)
            .group_by(postings.c.company_id)
        ).all()
    }

    applied_by_company: dict[int, int] = {}
    if posting_ids:
        # Same scoping and status filter as count_applied_for_postings, so the two agree by
        # construction on which rows count as a submission.
        applied_by_company = {
            int(row[0]): int(row[1])
            for row in conn.execute(
                select(postings.c.company_id, func.count(func.distinct(applications.c.job_id)))
                .select_from(postings)
                .join(applications, applications.c.job_id == postings.c.job_id)
                .where(
                    postings.c.id.in_(posting_ids),
                    applications.c.status.in_(APPLIED_STATUSES),
                )
                .group_by(postings.c.company_id)
            ).all()
        }

    # Survivor attribution (design §6.1), from the sweep the caller already ran. Derived by
    # SUBTRACTING suppressions from `open_by_company` rather than by re-counting survivors:
    # the two are the same population — every suppressed posting is an open posting the sweep
    # grouped — so this is arithmetic on one measurement, not a second one. It is marked
    # `unique` in the artifact and never presented as a cross-check against `open_postings`,
    # which is exactly the unfailable-assertion defect D-028 exists to forbid.
    complete = dedup.complete
    unique_by_company: dict[int, int] = (
        {
            company_id: open_count - dedup.suppressed_by_company.get(company_id, 0)
            for company_id, open_count in open_by_company.items()
        }
        if complete
        else {}
    )

    # A board with no open postings can still own a lead, if its posting closed mid-run. Keyed
    # off the union rather than off open_postings alone so a lead can never vanish from the
    # table — a missing lead reads as a smaller funnel, the one thing this artifact must not do.
    company_ids = (
        set(open_by_company)
        | set(eligible_by_company)
        | set(leads_by_company)
        | set(applied_by_company)
    )
    # A board whose every posting was suppressed still appears, with unique=0. Now a subset of
    # `open_by_company` by construction, since `unique` is derived from it — kept because the
    # union is what makes that guarantee independent of how `unique` is built.
    company_ids |= set(unique_by_company)
    if not company_ids:
        return ()
    meta = {
        int(row[0]): (str(row[1]), str(row[2]), str(row[3]))
        for row in conn.execute(
            select(companies.c.id, companies.c.provider, companies.c.slug, companies.c.source)
            .where(companies.c.id.in_(company_ids))
        ).all()
    }
    outcomes = [
        SourceOutcome(
            # Defensive only. `postings.company_id` is NOT NULL behind an enforced foreign
            # key, so a missing company row is unreachable — this is not a check, and an
            # earlier comment here wrongly claimed the kept-and-labelled row is what makes a
            # reconciliation catch it. Keeping it would in fact hide it, since its count is
            # still summed (D-028).
            provider=meta.get(company_id, ("unknown", "unknown", "unknown"))[0],
            board_slug=meta.get(company_id, ("unknown", "unknown", "unknown"))[1],
            company_source=meta.get(company_id, ("unknown", "unknown", "unknown"))[2],
            open_postings=int(open_by_company.get(company_id, 0)),
            eligible=int(eligible_by_company.get(company_id, 0)),
            leads=int(leads_by_company.get(company_id, 0)),
            applied=int(applied_by_company.get(company_id, 0)),
            stubs=int(stub_by_company.get(company_id, 0)),
            unique=unique_by_company.get(company_id, 0) if complete else None,
            # `assisted` stays not-instrumented: no suppressing kind in this slice can cross
            # a source boundary, so 0 would be a structural zero dressed as a measurement.
            # See the SourceOutcome docstring and design §6.2 before changing this.
            assisted=None,
        )
        for company_id in company_ids
    ]
    # Leads first: the artifact's job is to answer which source produced each lead, so the
    # boards that produced one belong at the top rather than buried among 118 rows.
    return tuple(
        sorted(
            outcomes,
            key=lambda item: (-item.leads, -item.eligible, -item.open_postings, item.board),
        )
    )


def count_applied_for_postings(conn: Connection, posting_ids: list[int]) -> int:
    """How many of these postings' jobs carry an application that was actually SUBMITTED.

    A snapshot at artifact-write time, not a property of the run: `applications` has no
    run_id and marking applied is a later, manual act. Scoped through `jobs` because an
    application hangs off the canonical job anchor, not off a posting, so it survives its
    posting being revised or closed.

    Status is filtered, not ignored. `create_application` defaults to `interested`, which
    means a lead was merely tracked — counting it would report a posting nobody applied to as
    a conversion, in the one stage that claims to measure conversion. `withdrawn` is excluded
    for the opposite reason: it is ambiguous, since interest can be withdrawn before applying.
    A closed catalog, so a new status is a visible decision rather than a silent bucket.
    """
    if not posting_ids:
        return 0
    job_ids = select(postings.c.job_id).where(postings.c.id.in_(posting_ids))
    return int(
        conn.execute(
            select(func.count(func.distinct(applications.c.job_id))).where(
                applications.c.job_id.in_(job_ids),
                applications.c.status.in_(APPLIED_STATUSES),
            )
        ).scalar_one()
    )


@dataclass(frozen=True)
class NeverCompleteBoard:
    """One watched board that has never recorded a `complete` scan, and what hangs on it.

    **Counts "no `complete` board scan has ever been recorded", which INCLUDES a board that
    has never been scanned at all.** The two causes differ; the consequence does not. Absence
    closure (`scan/apply.py::apply_board`) reaches `_process_missing` only under a `complete`
    snapshot, and the death sweep's `unreachable_by_the_scanner` excludes a watched company by
    construction — so under either cause no owner can ever retire these postings. Splitting
    them would add a second field with no second remedy behind it.

    **"Never" carries no time window, and must not grow one.** A threshold would need a
    configured staleness horizon and its own justification; "has this board ever produced a
    complete inventory" needs neither, and self-clears the moment one lands.

    `open_postings` is the size of the hole, counted straight out of `postings` rather than
    from `board_scans.postings_listed` — the same "count the deliverable through a different
    path" rule the rest of this module follows. A board holding none is not reported: there
    is nothing under it that cannot be retired.
    """

    provider: str
    board_slug: str
    open_postings: int

    @property
    def board(self) -> str:
        return f"{self.provider}:{self.board_slug}"


def watched_boards_never_complete(conn: Connection) -> tuple[NeverCompleteBoard, ...]:
    """The standing population neither liveness owner can retire (T117).

    Distinct from `ScanContext.boards_partial`, which is this run's EVENT: one partial scan is
    ordinary, and every provider emits one on a single per-posting parse error. What had no
    counter anywhere is the board that has produced nothing BUT those, run after run.

    `status = 'complete'` is checked over the board's whole history with no `run_id` and no
    `scan_kind` filter. Kind is deliberately not filtered: `apply_board` runs the same absence
    closure whatever wrote the snapshot, so a `complete` row of any kind is a real owner. (No
    lane can produce one today — `lanes/base.py` hard-codes `partial` — which is why the live
    population is what it is.)
    """
    # Aggregated BEFORE the company join, and the `complete` test is a flat `NOT IN` over
    # company ids rather than a correlated `NOT EXISTS`. Both matter: a correlated subquery
    # evaluated per joined POSTING row costs 7.8 s on a live-sized store (260k open postings,
    # 44k scan rows, no index on `board_scans.company_id`), and this shape costs 0.04 s for the
    # same answer. Measured, not assumed. `NOT IN` is safe here where `no_current_evaluation`'s
    # warning would bite: `board_scans.company_id` is NOT NULL, so the subquery cannot yield a
    # NULL and silently empty the result.
    open_by_company = (
        select(postings.c.company_id, func.count().label("open_postings"))
        .where(postings.c.status == "open")
        .group_by(postings.c.company_id)
        .subquery()
    )
    ever_complete = select(board_scans.c.company_id).where(board_scans.c.status == "complete")
    rows = conn.execute(
        select(companies.c.provider, companies.c.slug, open_by_company.c.open_postings)
        .select_from(
            companies.join(open_by_company, open_by_company.c.company_id == companies.c.id)
        )
        .where(companies.c.watched.is_(True))
        .where(companies.c.id.not_in(ever_complete))
        # Biggest hole first: the operator triages by how many postings are stranded, and a
        # stable order is what lets two runs' artifacts be diffed.
        .order_by(
            open_by_company.c.open_postings.desc(), companies.c.provider, companies.c.slug
        )
    ).all()
    return tuple(
        NeverCompleteBoard(provider=str(provider), board_slug=str(slug), open_postings=int(count))
        for provider, slug, count in rows
    )


#: How long a board may go without a `complete` scan before it is reported STALE, and the bands
#: the cohort is distributed over. A CLOSED catalog with an open-ended last band, so every age is
#: in exactly one band and an out-of-catalog age is not expressible.
#:
#: The 1-day floor is the program's own cadence, not a configured horizon: `get_watched_companies`
#: returns EVERY watched row and `scan.coordinator` reads from nowhere else, so a watched board is
#: attempted once per daily run. A board whose last `complete` is more than a day old therefore
#: missed at least one opportunity it was given, which is a measurement rather than a threshold.
#: Below that floor the board completed on its most recent opportunity and is reported as fresh.
STALE_COMPLETE_BANDS: tuple[tuple[int, int | None, str], ...] = (
    (1, 7, "1-6 days"),
    (7, 30, "7-29 days"),
    (30, None, "30+ days"),
)

#: How many boards `run_funnel` names before it summarises the rest as a count. T117 names all of
#: its boards because the class is 8 wide; this cohort is every watched board that has fallen a
#: day behind, which on the live store is a different order of magnitude.
NAMED_STALE_BOARDS = 10


def stale_complete_band(days: int) -> str:
    """Which band of :data:`STALE_COMPLETE_BANDS` an age falls in. Raises outside the catalog.

    A typed failure at the raise site rather than a `"other"` bucket: the last band is open-ended,
    so the only way here is an age below the fresh floor, which is a caller bug.
    """
    for low, high, label in STALE_COMPLETE_BANDS:
        if days >= low and (high is None or days < high):
            return label
    raise ValueError(f"age {days} days is below the stale floor and has no band")


@dataclass(frozen=True)
class StaleCompleteBoard:
    """One watched board that HAS completed a scan, but not recently, and what sits under it.

    **The complement of `NeverCompleteBoard`, and disjoint from it by construction** — that one
    requires no `complete` row in the whole history, this one requires at least one. A board that
    completed once and has not completed since was in neither cohort and nothing reported it.

    **Reporting only, and deliberately inert.** Nothing here retires, closes, probes or
    suppresses a posting: age alone never means dead, and a board at 30 days may simply have been
    answering `304 Not Modified` — `apply_board` writes `unchanged` for those and they are a
    genuine statement that the listing has not moved. What the age measures is how long it has
    been since anything could have CLOSED a posting on this board, which is the fact no artifact
    carried.

    `open_postings` is counted straight out of `postings`, on the same "count the deliverable
    through a different path" rule `NeverCompleteBoard` follows, and a board holding none is not
    reported.
    """

    provider: str
    board_slug: str
    open_postings: int
    last_complete_at: datetime
    days_since_complete: int

    @property
    def board(self) -> str:
        return f"{self.provider}:{self.board_slug}"

    @property
    def band(self) -> str:
        return stale_complete_band(self.days_since_complete)


def watched_boards_stale_complete(
    conn: Connection, *, now: datetime, sweep_nights: Mapping[str, int] | None = None
) -> tuple[StaleCompleteBoard, ...]:
    """The second liveness cohort (T126): completed once, not completed lately.

    Reached by the same grouped-aggregate shape `watched_boards_never_complete` uses and for the
    same measured reason — a correlated subquery per posting row costs 7.8 s on a live-sized
    store and this costs 0.04 s. `scan_kind` is not filtered here either: `apply_board` runs the
    same absence closure whatever wrote the snapshot.

    `now` is a parameter rather than a call to `utcnow()` so the age is the run's own instant,
    the same one every other funnel measurement is taken at, and so a test can pin a band without
    sleeping.

    Ordered STALEST FIRST, then by board, which is both the operator's triage order and a stable
    order two runs' artifacts can be diffed on.

    `sweep_nights` maps each provider on head scans to its `full_sweep_nights` (T340): only a sweep
    is `complete`, so such a board is stale only once its last one is that many days old, the
    night its schedule sweeps it at the latest. Every other board keeps the 1-day floor.
    """
    open_by_company = (
        select(postings.c.company_id, func.count().label("open_postings"))
        .where(postings.c.status == "open")
        .group_by(postings.c.company_id)
        .subquery()
    )
    last_complete = (
        select(
            board_scans.c.company_id,
            func.max(board_scans.c.finished_at).label("last_complete_at"),
        )
        .where(board_scans.c.status == "complete")
        .group_by(board_scans.c.company_id)
        .subquery()
    )
    rows = conn.execute(
        select(
            companies.c.provider,
            companies.c.slug,
            open_by_company.c.open_postings,
            last_complete.c.last_complete_at,
        )
        .select_from(
            companies.join(open_by_company, open_by_company.c.company_id == companies.c.id).join(
                last_complete, last_complete.c.company_id == companies.c.id
            )
        )
        .where(companies.c.watched.is_(True))
        .order_by(last_complete.c.last_complete_at, companies.c.provider, companies.c.slug)
    ).all()
    floor = STALE_COMPLETE_BANDS[0][0]
    sweeps = sweep_nights or {}
    out = []
    for provider, slug, count, last_complete_at in rows:
        days = (now - last_complete_at).days
        if days < max(floor, sweeps.get(str(provider), floor)):
            continue
        out.append(
            StaleCompleteBoard(
                provider=str(provider),
                board_slug=str(slug),
                open_postings=int(count),
                last_complete_at=last_complete_at,
                days_since_complete=days,
            )
        )
    return tuple(out)
