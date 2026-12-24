"""Assemble the per-run funnel artifact from the store and write it (P0 item 1).

The split is deliberate. `reports/run_funnel.py` is pure — counts in, artifact out, no
engine and no clock — and `store/run_funnel_queries.py` holds the reads. This module is the
only place that knows both, so the pure half stays testable without a database and the
queries stay testable without a pipeline.

It reads the run back out of the store rather than trusting the summary it is handed:
`CLAUDE.md` requires the deliverable be counted through a different path than the one that
produced it, and the two recounts are recorded as cross-checks so a disagreement is visible
in the artifact instead of being resolved silently in favour of whichever ran last.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any, TypeVar

from sqlalchemy import Connection, Engine, Row, select

from boardwatch.core.settings import Settings, load_settings
from boardwatch.delivery.apply_routes import ApplyRoutes
from boardwatch.delivery.form_questions import FormQuestionSweep
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import (
    ENGINE_KIND,
    engine_version,
    not_applicable_field_families,
)
from boardwatch.eligibility.final_gate import gate_engine_version
from boardwatch.eligibility.preflight import current_identity, engine_facts
from boardwatch.eligibility.read import current_evaluations_chunked
from boardwatch.extract.taxonomy import load_taxonomy
from boardwatch.projection.run import ProjectionLeadOutcome
from boardwatch.rank.direct_share import DirectShareReport
from boardwatch.rank.leveling import load_leveling
from boardwatch.rank.role_taxonomy import load_role_taxonomy, role_taxonomy_digest
from boardwatch.rank.tenant_assumptions import TenantAssumptionReport
from boardwatch.reports.abstain import AbstainReport, build_abstain_report
from boardwatch.reports.manifest import config_hash, profile_row_hash, routing_hash
from boardwatch.reports.run_funnel import (
    ApplyLaneCohort,
    BoardCoverageReport,
    CodeProvenance,
    DeathProbeReport,
    ExecutionProvenance,
    GateCounters,
    LaneReport,
    Lead,
    LivenessCheck,
    ResumeSweepCounts,
    RunFunnel,
    RunIdentity,
    RunManifest,
    ScanContext,
    SectionTiming,
    ShortlistCounts,
    StageDuration,
    StoreSize,
    build_projection_counters,
    build_run_funnel,
    identity_drift,
)
from boardwatch.store.abstain_queries import count_requirement_dispositions
from boardwatch.store.buried_queries import buried_good_leads
from boardwatch.store.delivery_queries import apply_lane_cohort
from boardwatch.store.queries import (
    current_posting_version_ids,
    get_profile,
    get_watched_companies,
    record_corpus_counts,
)
from boardwatch.store.run_funnel_queries import (
    CorpusCounts,
    DedupSweep,
    LaneCaptureCounts,
    SourceOutcome,
    TailoredArtifactCounts,
    count_applied_for_postings,
    count_by_source,
    count_corpus,
    count_lane_captures,
    count_open_postings,
    count_projected_tailored_artifacts,
    count_stub_postings,
    count_tailored_artifacts,
    count_unattributed_evaluations,
    delivered_apply_urls,
    lead_provenance,
    sweep_duplicates,
)
from boardwatch.store.tables import runs
from boardwatch.tailor.coverage import CoverageReport

# What a corpus looks like when there is no profile: the head is still countable, but nothing
# downstream of it has been judged, so every split is unknown rather than zero.
_EMPTY_VERDICTS: dict[str, int] = {}


def _corpus_without_profile(open_postings: int) -> CorpusCounts:
    """No profile means no identity to scope evaluations by, so nothing was judged.

    `no_current_evaluation` is the whole corpus — which is the truth, not a degradation: a
    run with no profile judged nothing, and the funnel should say so and still reconcile.
    """
    return CorpusCounts(
        open_postings=open_postings,
        evaluated=0,
        no_current_evaluation=open_postings,
        by_verdict=_EMPTY_VERDICTS,
        judged_this_run=0,
        cache_hit_prior_run=0,
        cache_hit_unattributed=0,
    )


def manifest_identity(
    settings: Settings,
    *,
    identity: tuple[str, str] | None,
    profile_row: Row[Any] | None,
) -> RunIdentity:
    """The manifest's six values, from `current_identity` and the profile row (T137).

    The ONE computation of them. `collect_run_funnel` builds the manifest from it and
    `run_pipeline` reads the run's start identity through it (`read_run_identity`), so a
    difference between the two readings is an input that moved. A second copy of this would be a
    second opinion able to drift from the first — the defect class T137 exists to report.
    """
    return RunIdentity(
        code_fingerprint=engine_version(),
        config_hash=config_hash(settings),
        profile_facts_hash=identity[0] if identity is not None else None,
        rules_hash=identity[1] if identity is not None else None,
        profile_row_hash=(
            profile_row_hash(
                skills=profile_row.skills_json,
                target_titles=profile_row.target_titles_json,
                exclude_titles=profile_row.exclude_titles_json,
                locations=profile_row.locations_json,
                remote_only=profile_row.remote_only,
                target_seniority_band=profile_row.target_seniority_band,
                leveling_digest=load_leveling(settings.config_dir).digest,
                taxonomy_version=load_taxonomy(settings.config_dir).version,
                role_taxonomy_digest=role_taxonomy_digest(
                    load_role_taxonomy(settings.config_dir)
                ),
                target_countries=profile_row.target_countries_json,
            )
            if profile_row is not None
            else None
        ),
        # T111. The SIXTH value. It reads the same `settings` object and adds nothing to any hash
        # above it — a run that flips a routing knob moves this and only this.
        routing_hash=routing_hash(settings),
    )


def read_run_identity(conn: Connection, settings: Settings) -> RunIdentity:
    """`manifest_identity` over the same two reads `collect_run_funnel` makes."""
    return manifest_identity(
        settings, identity=current_identity(conn, settings), profile_row=get_profile(conn)
    )


#: The `boardwatch` package directory — where the running code was imported from, which on the
#: daily driver is an EDITABLE checkout parked on whatever branch that tree is on.
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
#: Per git call. Provenance is reporting, and a hung git must cost the field, never the run.
_GIT_TIMEOUT_SECONDS = 5.0


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=_GIT_TIMEOUT_SECONDS,
    ).stdout


def code_provenance(root: Path) -> CodeProvenance | None:
    """The commit `root` is checked out at and whether its tree is dirty, or `None`.

    `None` — never a guess — when `root` is not a git checkout (a wheel install), when git is
    missing, fails or times out. FAIL-OPEN: nothing here may fail a run.

    `ls-files --error-unmatch` first, because a wheel installed into a virtualenv INSIDE a
    checkout sits in a git work tree without being part of it: `rev-parse HEAD` would answer
    with the enclosing checkout's commit, which names code that did not run. The package's own
    `__init__.py` being TRACKED is what makes `root` the source the process imported.

    `--no-optional-locks` on the status call: a plain `git status` refreshes and rewrites the
    index under `index.lock`, and this runs unattended against the owner's own checkout — a
    concurrent commit there must not meet a lock this took, and a run killed mid-call must not
    leave one behind.
    """
    try:
        _git(root, "ls-files", "--error-unmatch", "--", "__init__.py")
        commit = _git(root, "rev-parse", "HEAD").strip()
        dirty = bool(_git(root, "--no-optional-locks", "status", "--porcelain").strip())
    except (OSError, subprocess.SubprocessError):
        return None
    return CodeProvenance(commit=commit, dirty=dirty)


def read_code_provenance() -> CodeProvenance | None:
    """`code_provenance` of the package this process imported. The runner calls it as the run
    STARTS and hands the answer to `read_execution_provenance` (F11): read after the scan, it
    would name whatever the checkout had moved to an hour into the run."""
    return code_provenance(_PACKAGE_ROOT)


def read_execution_provenance(
    conn: Connection,
    settings: Settings,
    *,
    code: CodeProvenance | None,
    boards_attempted: int,
    skip_scan: bool,
    project: bool,
    liveness_prober: bool,
    top_n: int,
) -> ExecutionProvenance:
    """T137's execution provenance, from `settings`, the store and the command's own flags, and
    the `code` the run read at its start (`read_code_provenance`)."""
    return ExecutionProvenance(
        code=code,
        gate_engine_version=gate_engine_version(),
        gate_model=settings.gate.model,
        gate_effort=settings.gate.effort,
        lanes=settings.lanes_enabled,
        watched_companies=len(get_watched_companies(conn)),
        boards_attempted=boards_attempted,
        skip_scan=skip_scan,
        project=project,
        liveness_prober=liveness_prober,
        top_n=top_n,
    )


def read_store_size(engine: Engine) -> StoreSize | None:
    """T317. The store file and its `-wal` by `os.stat`, as of now; never raises.

    `None` when the engine has no file behind it (an in-memory store). A field is `None` when
    `os.stat` failed for a reason other than the file being absent; an absent `-wal` is a real
    `0`, because SQLite removes it at the last checkpoint. An absent db file is `None`.
    """
    name = engine.url.database
    if not name or name == ":memory:":
        return None
    path = Path(name.removeprefix("file:"))
    try:
        # SQLite keeps the `-wal` beside the RESOLVED file, so a symlinked store's WAL is beside
        # its target, not beside the link.
        path = path.resolve()
    except OSError:
        pass

    def size(target: Path, *, absent: int | None) -> int | None:
        try:
            return os.stat(target).st_size
        except FileNotFoundError:
            return absent
        except OSError:
            return None

    try:
        wal = path.with_name(path.name + "-wal")
    except ValueError:  # a path with no name (`/`): there is no store file to size
        return None
    return StoreSize(db_bytes=size(path, absent=None), wal_bytes=size(wal, absent=0))


T = TypeVar("T")


class SectionClock:
    """Times each funnel section's collection (T361), in the order the sections run.

    `perf_counter`, for the reason `StageClock` uses it. `on_close` is called as each section
    closes, so a caller can print it while a 600 s funnel is still running; a section that
    raises is recorded and the exception propagates, so the cost of the failing read is not lost.

    Reporting is best effort: `on_close` raising loses that one line, never the row, the
    section's own exception or the collection.
    """

    def __init__(self, on_close: Callable[[SectionTiming], None] | None = None) -> None:
        self.rows: list[SectionTiming] = []
        self._on_close = on_close

    def add(self, name: str, seconds: float) -> None:
        """Record a section timed elsewhere (the board-coverage load runs before the funnel)."""
        row = SectionTiming(name=name, seconds=seconds)
        self.rows.append(row)
        if self._on_close is not None:
            try:
                self._on_close(row)
            except Exception:  # noqa: BLE001 - a failed progress line must not cost the funnel
                pass

    def call(self, name: str, fn: Callable[..., T], *args: Any) -> T:
        """`fn(*args)`, timed as one section. For a read made inside another call's arguments."""
        with self.time(name):
            return fn(*args)

    @contextmanager
    def time(self, name: str) -> Iterator[None]:
        start = perf_counter()
        try:
            yield
        finally:
            self.add(name, perf_counter() - start)


def collect_run_funnel(
    engine: Engine,
    settings: Settings,
    *,
    run_id: int,
    scan: ScanContext,
    shortlist: ShortlistCounts | None,
    liveness: LivenessCheck | None = None,
    # D-325. `None` means the measured-death sweep did NOT run, never that it found nothing.
    death_probe: DeathProbeReport | None = None,
    # T96. `None` means the Greenhouse application-form sweep did NOT run — no fetcher, a budget
    # of 0, or it raised — never that it found no candidates.
    form_questions: FormQuestionSweep | None = None,
    resume_sweep: ResumeSweepCounts | None = None,
    # T42. `None` means the gate was NOT armed this run (`settings.gate.enabled` False),
    # never that it judged nothing.
    gate: GateCounters | None = None,
    # T43 appended `pending_tailor`: a review-lane lead delivered with no PDF.
    tailored: list[tuple[int, str, str, Path, bool, bool]],
    tailor_failed: int,
    execution_deferred: int = 0,
    execution_deferred_after_projection: int = 0,
    # P5a. `projection_ran` is the ONLY thing that decides whether the artifact carries a
    # `projection` stage — never whether `projection_outcomes` is non-empty. A projected run can
    # legitimately count nothing (the preflight refused before the loop, or every shortlisted lead
    # was withheld as gone), and the converse hazard is real too: `_retract_projected` would leave
    # `PROJECTED: -1` on a counter it was called against with no `PROJECTED` key, which is
    # unreachable today only because `ResumeLineageMismatch` has one raise site gated on a lineage
    # being present. Reading the run's own verdict instead means neither accident can move the
    # stage in or out of the artifact.
    #
    # REQUIRED, with no default. A default of `False` fails in the omission direction: a caller
    # that forgot the argument would silently claim projection never ran and drop the whole stage
    # from the artifact, which reads as a legitimate authored run rather than as a mistake. There
    # is no safe default in the other direction either — `True` would fabricate an empty stage on
    # every authored run — so the honest answer is that the caller must state it and the type
    # checker enforces that it did.
    projection_ran: bool,
    projection_outcomes: Mapping[ProjectionLeadOutcome, int] | None = None,
    rewrite_rows: list[dict[str, object]],
    coverages: Sequence[CoverageReport | None] = (),
    # D-274. Loaded by the CALLER (`runner._load_board_coverage`) and passed in, because the
    # morning artifact must render the identical object: `held` has no run dimension, so two
    # loads can disagree. Building it here would reintroduce exactly that drift.
    board_coverage: BoardCoverageReport | None = None,
    # D7. Built by the pipeline's lane stage and passed straight through: a lane's outcome
    # counters are in-memory tallies of requests it made, and the postings it DID land are
    # already counted by the per-source table (a lane company carries `company_source='lane'`,
    # so the attribution comes free). Its new reach and applied snapshots ARE read back out of
    # the store below (T191), as cross-checks against these self-reports. Required
    # rather than defaulted here, unlike in the pure builder: this module has exactly one caller
    # and a forgotten argument should be a type error rather than a silently lane-less artifact.
    lanes: Sequence[LaneReport],
    # Timed by the CALLER (`runner._StageClock`) and passed straight through: stage wall clock
    # is in-memory measurement of work the pipeline did, with nothing to read back out of the
    # store. `None` means the run was not timed at all — the honest reading for a stored
    # artifact written before this shipped — which is not the same as an empty sequence.
    stage_durations: Sequence[StageDuration] | None,
    # T137. The identity `run_pipeline` read before ranking, through `read_run_identity`. `None`
    # means NOT MEASURED — every caller outside `run_pipeline`, and a start reading that failed —
    # and the artifact says so rather than reporting a stable run.
    start_identity: RunIdentity | None = None,
    # T137. `None` means not recorded, and the section says so.
    execution_provenance: ExecutionProvenance | None = None,
    # T185. `None` means the ranker did not run, and the section says so.
    tenant_assumptions: TenantAssumptionReport | None = None,
    # D-674. `None` means no attribution was collected, and the section says so.
    direct_share: DirectShareReport | None = None,
    # The routes that attribution classified with. The store recount routes by these, so a routes
    # file edited mid-run cannot make the two disagree.
    direct_routes: ApplyRoutes | None = None,
    errors: list[str],
    board_moves: Sequence[str] = (),
    fatal: str | None,
    # T361. Times each section's collection. The caller passes its own to print as sections close
    # and to add the sections it timed itself; omitted, the funnel is still timed.
    sections: SectionClock | None = None,
) -> RunFunnel:
    """Read every count this run's funnel needs, then hand them to the pure builder.

    `tailored` is (posting_id, company, title, out_dir, pdf_built, pending_tailor) per lead —
    plain tuples so this module does not import `PipelineSummary` and make pipeline -> reports
    -> pipeline a cycle. `coverages` is one per-lead coverage report in the SAME order (P4 item
    6), passed separately from the tuple exactly as `rewrite_rows` is.
    """
    clock = sections if sections is not None else SectionClock()
    catalog = load_rules(settings.config_dir)
    posting_ids = [posting_id for posting_id, _, _, _, _, _ in tailored]

    with engine.connect() as conn:
        with clock.time("identity"):
            identity = current_identity(conn, settings)
            profile_row = get_profile(conn)
        if identity is None:
            with clock.time("corpus"):
                corpus = _corpus_without_profile(count_open_postings(conn))
            abstain: AbstainReport = build_abstain_report(
                catalog, {}, not_applicable_families=frozenset()
            )
        else:
            profile_hash, rules_hash = identity
            with clock.time("corpus"):
                corpus = count_corpus(
                    conn,
                    profile_hash=profile_hash,
                    rules_hash=rules_hash,
                    engine_kind=ENGINE_KIND,
                    engine_version=engine_version(),
                    run_id=run_id,
                )
            with clock.time("abstain"):
                # Same scope as `eligibility abstain`: the CURRENT evaluation of every OPEN
                # posting. Keeping the scopes identical is what lets the two be compared at all.
                versions = current_posting_version_ids(conn, None)
                evals = current_evaluations_chunked(
                    conn, list(versions.values()), *identity
                )
                counts = count_requirement_dispositions(
                    conn, [eid for eid, _ in evals.values()]
                )
                # `identity` came from `current_identity`, which only returns non-None when a
                # profile row exists — so the profile is guaranteed here.
                assert profile_row is not None
                na = not_applicable_field_families(
                    engine_facts(profile_row.eligibility_facts_json, settings.config_dir),
                    catalog,
                )
                abstain = build_abstain_report(catalog, counts, not_applicable_families=na)

        # ONE corpus-wide duplicate sweep, read by two consumers: the per-source `unique`
        # column and the funnel's `dedup` stage. Run here rather than inside `count_by_source`
        # so the stage and the column cannot disagree about a corpus that moved between them.
        with clock.time("dedup"):
            dedup: DedupSweep = sweep_duplicates(conn)
        # Per board (P0 item 3). Passed the identity rather than the two hashes so a run with
        # no profile reports every board's `eligible` as 0 without a second code path.
        with clock.time("sources"):
            sources: tuple[SourceOutcome, ...] = count_by_source(
                conn,
                identity=identity,
                engine_kind=ENGINE_KIND,
                engine_version=engine_version(),
                run_id=run_id,
                posting_ids=posting_ids,
                dedup=dedup,
            )
        with clock.time("tailored_artifacts"):
            tailored_artifacts: TailoredArtifactCounts = count_tailored_artifacts(conn, run_id)
        # An INDEPENDENT recount of the projected leads: artifact rows whose meta carries the
        # projection lineage, read here rather than derived from the counter the loop incremented.
        # Read only on a projected run — on an authored one the answer is 0 by construction and
        # there is nothing to compare it with.
        with clock.time("projected_lineage"):
            projected_lineage_rows = (
                count_projected_tailored_artifacts(conn, run_id) if projection_ran else 0
            )
        # T191. Every lane number is the lane's own tally, so its new reach and applied snapshots
        # are recounted here from `board_scans`/`posting_events`. Read only when a lane reported:
        # a lane that did not run gets no row, never a store count of zero.
        with clock.time("lane_captures"):
            lane_captures: LaneCaptureCounts | None = (
                count_lane_captures(conn, run_id, {lane.name: lane.admitted for lane in lanes})
                if lanes
                else None
            )
        # T110. B8's volume cohort, read HERE and not from the leads this function was handed.
        # The two answer different questions and the ordering is what separates them: a lead's
        # `pending_tailor` flag — which the `pdf` stage enters at — was stamped before the tailor
        # loop, while `runner`'s application-form sweep runs after the render and before this
        # artifact is written. So a rendered apply-lane lead that the sweep hard-stopped in the
        # same run is inside `pdf.entered` and is NOT in this cohort, which is the whole point.
        #
        # Read through `apply_lane_cohort` rather than recomputed from `tailored` for the reason
        # every other count in this block is read back out of the store: the funnel must count
        # the deliverable through a different path than the one that produced it, and this one
        # re-runs the real `review_gate.lane` over the state the run actually left behind.
        with clock.time("apply_lane"):
            apply_lane = ApplyLaneCohort(
                placements=apply_lane_cohort(conn, run_ids={run_id}).get(run_id, ())
            )
        # F7. The config that read — and the queue sync after this artifact — actually used:
        # `delivered_unapplied` calls `load_settings()` itself rather than taking the run's
        # `Settings`, so a `config.toml` edit mid-run moves every lead's final lane while
        # `settings` here still holds the start. Loaded beside the cohort read, through the same
        # call, so the drift check below compares what those read sites saw.
        read_site_settings = load_settings()
        # Judge-cleared, never delivered. A standing population reported beside the funnel,
        # never a drop within it, so nothing below reconciles against it.
        # Read ONCE per run: `_emit_funnel` hands this same result to the buried alert.
        with clock.time("buried"):
            buried = buried_good_leads(conn, settings)
        with clock.time("marked_applied"):
            marked_applied = count_applied_for_postings(conn, posting_ids)
        with clock.time("unattributed_evaluations"):
            unattributed = count_unattributed_evaluations(conn)
        with clock.time("lead_provenance"):
            provenance = lead_provenance(conn, posting_ids)
        with clock.time("stub_postings"):
            stub_postings = count_stub_postings(conn)
        # D-683. The delivered leads' stored links routed afresh, not the ranking-time
        # classification the attribution was built from, through the routes the ranker read (a
        # mid-run edit of the file must not move the count). Only when the attribution measured
        # something: a share that was inert or off classified nothing to compare against.
        delivered_direct_from_store: tuple[int, int] | None = None
        if direct_share is not None and direct_share.measured and direct_routes is not None:
            with clock.time("delivered_direct"):
                urls = delivered_apply_urls(conn, posting_ids)
                direct_count = sum(direct_routes.is_direct_auto(url) for url in urls.values())
                delivered_direct_from_store = (direct_count, len(urls) - direct_count)
        row = conn.execute(
            select(runs.c.started_at, runs.c.finished_at, runs.c.status).where(
                runs.c.id == run_id
            )
        ).one_or_none()

    # The corpus counts, onto the run row (D-371). Written from the `corpus` object the block
    # above already produced rather than re-counted: `count_corpus` is five sweeps over the
    # whole open corpus, and a second independent sweep here would not only pay that cost
    # twice, it could DISAGREE with the artifact — two numbers for one run's corpus, with
    # nothing to say which is authoritative.
    #
    # Before the manifest and the artifact write, so the counts survive a later reporting
    # failure. Everything from `RunManifest(` down can raise (the caller catches it, records
    # the failure and stays fail-open, D-287); a corpus collapse is exactly the kind of
    # upstream change that could also break artifact rendering, and the run whose numbers the
    # detector most needs must not be the one run that recorded none.
    #
    # `candidates` folds the two DELIVERABLE verdicts. `ineligible` cannot become a lead, so
    # it is not a candidate; the fold is a monitoring numerator, and the funnel's own verdict
    # stage keeps the split unfolded for every reader.
    with clock.time("record_corpus_counts"):
        record_corpus_counts(
            engine,
            run_id,
            open_postings=corpus.open_postings,
            evaluated=corpus.evaluated,
            candidates=(
                corpus.by_verdict.get("eligible", 0) + corpus.by_verdict.get("uncertain", 0)
            ),
        )

    # T137. The END reading, through the function the start reading used — see
    # `manifest_identity`.
    with clock.time("manifest"):
        end_identity = manifest_identity(settings, identity=identity, profile_row=profile_row)
    manifest = RunManifest(
        code_fingerprint=end_identity.code_fingerprint,
        config_hash=end_identity.config_hash,
        profile_facts_hash=end_identity.profile_facts_hash,
        rules_hash=end_identity.rules_hash,
        profile_row_hash=end_identity.profile_row_hash,
        # `runs.status` is `running` until finish_run stamps it; a funnel written from the
        # pipeline's finally block reads the terminal value finish_run just wrote (D-029).
        status=row.status if row is not None else "running",
        # D-323. In plain text beside `config_hash`, which already covers it: a hash cannot
        # tell a reader whether the hard US gate was armed, and without that each lead's
        # `location_class` is a verdict with no claim attached to it.
        location_filter_mode=settings.location_filter_mode,
        routing_hash=end_identity.routing_hash,
        # T204. What each lead's `location_class` is derived against — the set the gates read.
        target_countries=(
            None if profile_row is None else tuple(profile_row.target_countries_json)
        ),
    )

    leads = [
        Lead(
            posting_id=posting_id,
            title=title,
            company=company,
            # A lead whose company row vanished is a real anomaly, so it is labelled as
            # unknown rather than dropped from the table — a missing lead reads as a smaller
            # funnel, which is the one thing this artifact must never do.
            provider=provenance[posting_id].provider if posting_id in provenance else "unknown",
            board_slug=(
                provenance[posting_id].board_slug if posting_id in provenance else "unknown"
            ),
            company_source=(
                provenance[posting_id].company_source if posting_id in provenance else "unknown"
            ),
            out_dir=str(out_dir),
            pdf_built=pdf_built,
            # D-323. `None` on a lead whose posting row did not resolve, the same anomaly the
            # three fields above label `"unknown"` — which is what distinguishes it from a
            # posting that resolved and named no place.
            locations=provenance[posting_id].locations if posting_id in provenance else None,
            pending_tailor=pending_tailor,
        )
        for posting_id, company, title, out_dir, pdf_built, pending_tailor in tailored
    ]

    build_start = perf_counter()
    funnel = build_run_funnel(
        run_id=run_id,
        started_at=row.started_at if row is not None else None,
        finished_at=row.finished_at if row is not None else None,
        manifest=manifest,
        scan=scan,
        corpus=corpus,
        shortlist=shortlist,
        liveness=liveness,
        death_probe=death_probe,
        form_questions=form_questions,
        resume_sweep=resume_sweep,
        gate=gate,
        apply_lane=apply_lane,
        buried=buried,
        dedup=dedup,
        sources=sources,
        leads=leads,
        tailor_failed=tailor_failed,
        execution_deferred=execution_deferred,
        execution_deferred_after_projection=execution_deferred_after_projection,
        projection=(
            build_projection_counters(projection_outcomes or {}) if projection_ran else None
        ),
        projected_lineage_rows=projected_lineage_rows,
        tailored_artifacts=tailored_artifacts,
        marked_applied=marked_applied,
        stub_postings=stub_postings,
        rewrite_rows=rewrite_rows,
        unattributed_evaluations=unattributed,
        abstain=abstain,
        coverages=coverages,
        board_coverage=board_coverage,
        lanes=lanes,
        lane_captures=lane_captures,
        stage_durations=stage_durations,
        # Against the read sites' config, not `end_identity`'s: the manifest keeps naming the
        # config the run started, ranked and judged under, and the drift names the two config
        # values when the file the finalize-time reads loaded no longer hashes the same (F7).
        identity_drift=(
            None
            if start_identity is None
            else identity_drift(
                start_identity,
                replace(
                    end_identity,
                    config_hash=config_hash(read_site_settings),
                    routing_hash=routing_hash(read_site_settings),
                ),
            )
        ),
        provenance=execution_provenance,
        tenant_assumptions=tenant_assumptions,
        direct_share=direct_share,
        delivered_direct_from_store=delivered_direct_from_store,
        # Read where it always was, after the projection counters and the identity drift: the WAL
        # moves with checkpoint timing, so the sample point is part of what the number means.
        store_size=clock.call("store_size", read_store_size, engine),
        errors=errors,
        board_moves=board_moves,
        fatal=fatal,
    )
    # `store_size` is read inside the builder's arguments and has its own row, so it is taken out
    # of this one: the rows must add up without counting it twice.
    in_build = sum(row.seconds for row in clock.rows if row.name == "store_size")
    clock.add("build", perf_counter() - build_start - in_build)
    return replace(funnel, section_timings=tuple(clock.rows))
