"""The pipeline run — scan, then eligibility, then tailor, all under one `runs` row (D-016).

Before this, no code path had a `run_id` in scope where an evaluation or an artifact was
written: `insert_run` lived inside the scan's file lock, eligibility ran later as a `top`
preflight side-effect, and tailoring ran later still, one posting at a time. The only thing
stitching the three together was `.agent/bin/bw-daily`, gitignored shell that is not part of
the product. This module is what that becomes.

**The scan stage creates the row, and the pipeline finishes it.** That split matters and is
not the rejected "run_id = the scan run" option from D-016: what the id *denotes* is the
pipeline, but the INSERT has to happen where the scan's file lock already protects it.
Minting before the lock would migrate the schema and write a row outside the lock — exactly
what `coordinator.py`'s deferred `ensure_schema` exists to prevent — and would strand a row
whenever another scan holds the lock. With `--no-scan` there is no lock to sit inside, so the
pipeline mints its own.

`finished_at` is stamped once, at the end, by whoever owns the run. Each stage receives the
id rather than minting its own; run standalone, each still mints one, which is what keeps
`run_id IS NULL` meaning solely "predates run attribution" (D-019).
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import timedelta
from itertools import zip_longest
from pathlib import Path
from threading import Thread
from time import perf_counter, sleep
from typing import TYPE_CHECKING

from rich.console import Console
from sqlalchemy import Connection as SAConnection
from sqlalchemy import Engine, func, or_, select

from boardwatch.cli.top_cmd import is_held_lane_copy
from boardwatch.core.clock import utcnow
from boardwatch.core.dedup import Suppression
from boardwatch.core.identity_kinds import IDENTITY_ALGORITHM_VERSION, SUPPRESSING_KINDS
from boardwatch.core.lineage import ResumeSourceLineage
from boardwatch.core.liveness import Liveness
from boardwatch.core.models import CONVERGED_SECONDHAND, RawPosting
from boardwatch.core.politeness import Fetcher
from boardwatch.core.regroup import plan_regrouping
from boardwatch.core.settings import Settings
from boardwatch.delivery.api import (
    NEAR_MISS_PREFIX,
    WAITING_PREFIX,
    compute_near_miss_report,
    resolve_owner_name,
)
from boardwatch.delivery.apply_routes import ApplyRoutes, load_apply_routes
from boardwatch.delivery.form_questions import FormQuestionSweep, sweep_form_questions
from boardwatch.delivery.queue import (
    DEFAULT_QUEUE_ROOT,
    QueueLockHeldError,
    manual_queue_rows,
    refresh_queue,
    released_stubs,
    standing_queue_rows,
)
from boardwatch.delivery.review_gate import REVIEW_DIR, classify
from boardwatch.eligibility.audit import AuditView, load_audit
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import ProfileRowInvalid
from boardwatch.eligibility.final_gate import gate_effort_key
from boardwatch.eligibility.preflight import current_identity, current_judge_inputs
from boardwatch.eligibility.read import (
    NO_REQUIREMENT_FLAGS,
    current_gate_seniority,
    current_gate_verdicts,
    current_level_readings,
    current_requirement_flags,
    current_verdicts,
)
from boardwatch.extract.preflight import refresh_profile_taxonomy
from boardwatch.extract.taxonomy import load_taxonomy
from boardwatch.lanes.admission import CompanyBudget
from boardwatch.lanes.base import Lane, LaneCompanySnapshot, LaneContext, LaneResult, lane_snapshot
from boardwatch.lanes.dereference import posting_requisition_key
from boardwatch.lanes.facets import (
    MINED_FACET_WINDOW_DAYS,
    LaneFacets,
    company_nets,
    hub_nets,
    mined_facet_candidates,
    role_facets,
    surviving_mined_facets,
)
from boardwatch.lanes.hiringcafe import HiringCafeLane
from boardwatch.lanes.indeed import IndeedLane
from boardwatch.lanes.jobapps import JobAppsLane
from boardwatch.lanes.jsonld import JsonLdLane
from boardwatch.lanes.linkedin import LANE_PROVIDER as LINKEDIN_PROVIDER
from boardwatch.lanes.linkedin import LinkedInLane, search_urls
from boardwatch.llm.gate_judge import (
    GateStageResult,
    LimitWait,
    run_gate_backlog,
    run_gate_refresh,
    run_gate_stage,
)
from boardwatch.notify.alert_escalation import escalate_alerts
from boardwatch.notify.apply_lane_drought import check_apply_lane_drought
from boardwatch.notify.apply_lane_volume import check_apply_lane_volume
from boardwatch.notify.buried_good_lead import check_buried_good_lead
from boardwatch.notify.corpus_regression import check_corpus_regression
from boardwatch.notify.delivery_drought import check_delivery_drought
from boardwatch.notify.heartbeat import send_heartbeat
from boardwatch.notify.intake_death import check_intake_death
from boardwatch.notify.lane_kept_none import lanes_that_kept_none
from boardwatch.notify.liveness_blind import check_liveness_blind
from boardwatch.notify.scan_health import degraded_scan_alert, scan_outage_alert
from boardwatch.pipeline.death_probe import (
    LinkedInHeadStart,
    ListingProber,
    linkedin_pages,
    mass_death_alert,
    strike_from_shortlist,
    sweep_unwatched_deaths,
)
from boardwatch.pipeline.freshness import folders_reconcile
from boardwatch.pipeline.funnel_writer import (
    SectionClock,
    collect_run_funnel,
    read_code_provenance,
    read_execution_provenance,
    read_run_identity,
)
from boardwatch.pipeline.lane_preference import lane_preference
from boardwatch.pipeline.live_text import reject_by_live_text
from boardwatch.pipeline.liveness import (
    INDEED_SHORTLIST_REQUESTS,
    IndeedStatusProber,
    LivenessProber,
    asks_linkedin_guest,
    check_leads,
)
from boardwatch.pipeline.local_twin import find_closed_twin_wrappers, record_local_twins
from boardwatch.pipeline.on_disk_links import drain_grnh_seeds, record_on_disk_links
from boardwatch.pipeline.policy import run_policy_version
from boardwatch.pipeline.progress import StageProgress
from boardwatch.pipeline.run_status import RunStatus, reporting_run_status
from boardwatch.pipeline.slate_cut import SlateCutRecord, gate_readings
from boardwatch.pipeline.value_shadow import ValueShadow
from boardwatch.profile_bundle.paths import resolve_bundle_root
from boardwatch.projection.errors import ProjectionError
from boardwatch.projection.run import (
    ISSUE_SCOPE,
    ProjectionAvailability,
    ProjectionLeadOutcome,
    ProjectionRunContext,
    classify_availability,
    classify_lead_outcome,
    project_for_posting,
    resolve_projection_run,
)
from boardwatch.providers.ashby import embedded_job_url
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.direct_share import DirectShareTally, attribute
from boardwatch.rank.role_gate import taxonomy_role_verdict
from boardwatch.rank.role_taxonomy import declared_field, load_role_taxonomy
from boardwatch.rank.slate_order import IN_BAND, cut_group, seniority_first_cut
from boardwatch.rank.tenant_assumptions import (
    TenantAssumptionReport,
    TenantAssumptionTally,
    review_gate_reached,
    ungrounded_reasons,
)
from boardwatch.rank.title_band import profile_target_band, title_band_reader
from boardwatch.reports.board_coverage import CoverageReport as BoardCoverageReport
from boardwatch.reports.board_coverage import build_report as build_board_coverage_report
from boardwatch.reports.morning import MorningLead, build_morning, write_morning
from boardwatch.reports.resume_gate import LeadArtifactError, RenderToolMissingError
from boardwatch.reports.run_funnel import (
    ApplyLaneCohort,
    CodeProvenance,
    CrossCheck,
    DeathProbeReport,
    ExecutionProvenance,
    GateCounters,
    HostFetchCost,
    LaneReport,
    LivenessCheck,
    PendingDetailReport,
    ProviderFetchCost,
    ResumeSweepCounts,
    RunIdentity,
    ScanContext,
    ShortlistCounts,
    StageDuration,
    WrittenArtifact,
    write_run_funnel,
)
from boardwatch.reports.tailor import ResumeLineageMismatch, default_compile_runner, run_tailor
from boardwatch.scan.apply import apply_board
from boardwatch.scan.board_moves import follow_board_moves
from boardwatch.scan.coordinator import (
    ScanSummary,
    is_systemic_scan_outage,
    scan_lease,
    scan_under_lease,
    systemic_scan_outage_reason,
)
from boardwatch.scan.sweep import sweep_nights_by_provider
from boardwatch.store import tables
from boardwatch.store.app_state import get_state, set_state
from boardwatch.store.application_destinations import (
    effective_apply_url,
    read_application_destinations,
    record_application_destination,
    verified_application_url,
)
from boardwatch.store.applications import applied_job_ids
from boardwatch.store.artifacts import record_artifact
from boardwatch.store.buried_queries import BuriedLeads
from boardwatch.store.coverage_queries import load_board_coverage
from boardwatch.store.db import ensure_schema, write_connection
from boardwatch.store.delivery_queries import (
    QueueRow,
    form_question_hits,
    lane_decision,
    requisition_holder_urls,
    revised_since_build_ids,
)
from boardwatch.store.facet_queries import delivered_postings, facet_trials
from boardwatch.store.identity_queries import load_identities
from boardwatch.store.ledger_queries import live_dispositions, record_disposition
from boardwatch.store.owner_holds import OwnerHoldError, owner_holds
from boardwatch.store.posting_blobs import posting_body
from boardwatch.store.queries import (
    RUN_FAILED,
    RUN_OK,
    append_run_error,
    company_exists,
    current_posting_versions,
    finish_run,
    first_seen_since_clause,
    get_profile,
    insert_run,
    jobapps_employer_url,
    posting_slugs,
    reap_stale_runs,
    run_kind,
    upsert_lane_company,
    watched_company_names,
)
from boardwatch.store.queue_state import (
    manual_job_ids,
    not_senior_job_ids,
    reported_job_ids,
    skipped_job_ids,
)
from boardwatch.store.regroup import (
    apply_merges,
    job_anchors,
    protected_job_ids,
    queue_action_job_ids,
)
from boardwatch.store.run_funnel_queries import (
    TAILORED_KIND,
    lead_provenance,
    watched_boards_never_complete,
    watched_boards_stale_complete,
)
from boardwatch.store.seed_queries import (
    LaneSeed,
    record_seed_attempt,
    record_seeds,
    unresolved_seeds,
)
from boardwatch.store.tables import companies, postings, runs
from boardwatch.tailor.coverage import CoverageReport
from boardwatch.tailor.load import ResumeLoadError
from boardwatch.tailor.persona import PersonaError
from boardwatch.tailor.render.latex import TemplateArtifactError

if TYPE_CHECKING:
    # Type-only. `top_cmd` imports from the CLI layer, and importing it at runtime module scope
    # makes pipeline -> cli -> pipeline a cycle the moment `run_cmd` imports this — which is why
    # `run_pipeline` imports it inside the function body. `from __future__ import annotations`
    # keeps the annotation below a string, so nothing is evaluated at import time.
    from boardwatch.cli.top_cmd import RankedPosting

# A display limit, never a filter: everything beyond it is counted into `capped_by_top_n` and
# stays status='open'.
#
# D-272 raised this 8 -> 40 because 8 discarded 3,502 postings per run that had cleared every
# gate, and because **40 matched job-apps' measured median of 42 A DAY**. That justification was
# per-DAY and it did not survive D-288: the launchd job now fires 8 times a day, so 40 per RUN is
# 320 a day — 7.6x the median it was chosen to match. The two decisions were taken separately and
# neither noticed the other.
#
# Lowered to 10 (D-293, owner's ruling) as a HOLDING value, not a new equilibrium. The cost of this
# cap is the render — every lead is a tailored résumé and a PDF — and D-292 measured that ~51% of
# what currently reaches the shortlist is not a software role at all. Producing 320 résumés a day
# against a half-junk pile is the waste this avoids; 10 x 8 runs = 80/day, which still clears
# B1's >= 10 net-new leads/day comfortably.
#
# **Do not raise this until the D-293 precision work has landed.** 0 was considered and REFUSED:
# it produces no leads at all, so it fails B1 outright and would stall the provisional pass while
# Gate P3's clean-tick counter kept running.
DEFAULT_TOP_N = 10

# T511: how many waiting jobs a refill asks about for each open place. They are old: on run 3106,
# 18 of the 61 leads found over 30 days ago were open.
_REFILL_ASKS_PER_PLACE = 3

# A lane is constructed from `Settings` rather than from nothing, so the one knob it owns —
# `lane_posting_budget`, the ceiling on JD-body GETs it may make in a run — reaches it without
# the lane importing config itself. `LaneResult` is the only thing it hands back.
#
# The second argument is the run's facets, and it is passed in for a reason a default could
# not serve: they are derived from the user's PROFILE row and her own delivered leads, both of
# which live in the store, and a lane that reached into the store to find its own search terms
# would be both untestable and the one place a hardcoded role query could hide. Explicit at every
# registration site, so a new lane cannot quietly forget to be multi-tenant.
#
# The two halves arrive APART. Every faceted lane gets `profile` — those are the titles the user
# asked for. `mined` is this repo's inference from her delivered leads, and it goes only to the
# lane whose own conversion record is the evidence for it, so mining cannot quietly spend another
# lane's request budget.
LaneFactory = Callable[[LaneContext], Lane]



def _record_run_error(engine: Engine, run_id: int, note: str) -> None:
    """`append_run_error`, guarded (T314). Every caller is a finalize-block handler that has
    already caught one failure; if the store refuses this write too (`SQLITE_BUSY`), a second
    exception escaping here would skip the rest of the block — the queue sync, the soft alerts,
    `_emit_morning` and the heartbeat. The note still reaches the digest through
    `summary.errors`, which every caller appends to first."""
    try:
        append_run_error(engine, run_id, note)
    except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
        print(f"  ! could not record a run error ({exc}): {note}", file=sys.stderr)


#: T315: the near-miss stage's time budget. Six times its measured cost on the live store
#: (98.7 s, 2026-11-18); past it the stage records "not written" rather than running on.
NEAR_MISS_BUDGET_SECONDS = 600.0
#: How many SQLite VM steps pass between deadline checks: rare enough to cost nothing measurable.
NEAR_MISS_CHECK_STEPS = 100_000

def _linkedin_lane(ctx: LaneContext) -> LinkedInLane:
    """The LinkedIn lane for one run. `ctx.rotation_index` selects this run's slice of the matrix.

    **`rotation_index` HAS NO DEFAULT ON PURPOSE**, which is now enforced on `LaneContext`
    itself: a default of 0 is a silent-zero path — every caller that forgot to pass one would
    draw the same cells of the matrix forever, the rotation would never advance, and no test
    would go red, because the lane would still fetch, still report, and still look correct.

    **The nets cross the hubs with `facets.profile` ONLY, never `facets.mined`, and that
    boundary lives here.** `search_facets` gets both halves because a USA-wide search is one
    request per term either way. A NET is one request per term PER HUB, so folding the mined
    half in multiplies the matrix — and therefore the number of days a full rotation takes — by
    however many titles this repo happened to infer that week. The user's DECLARED targets would
    reach each metro proportionally later, which is the one thing the net exists to do. Mined
    facets are already searched USA-wide by the facet path above; they are an inference from
    delivered leads, not an ask, and they do not get to slow down the ask.

    **The COMPANY cells need no new URL shape** — a cell is `"Acme Corp" software engineer`, an
    ordinary keyword string that `search_urls` already `quote`s into the one parameter it belongs
    to. They do need their OWN parameter rather than a slot in `search_facets`, and the plan that
    called for the latter was wrong: a facet returning zero cards is a structural failure the lane
    errs loud about, while a cell naming one employer legitimately matches nothing most runs. See
    `LinkedInLane.__init__`, which owns that distinction.

    They cross `facets.profile` only, like the nets and for a stricter version of the same
    reason — `company_nets` caps the term axis at one, because 14 titles against 443 watched
    companies is a 358-day rotation and a rotation nothing revisits buys nothing. The mined half
    is excluded a second time over: it is an inference, and inferring a title AND an employer at
    once compounds two guesses into one request.

    Off unless `lane_company_combos_per_run` is set, so this path adds exactly zero requests to
    every existing run until an operator arms it.
    """
    return LinkedInLane(
        posting_budget=ctx.settings.lane_posting_budget,
        search_facets=ctx.facets.profile + ctx.facets.mined,
        search_companies=company_nets(
            ctx.facets.profile,
            ctx.watched_companies,
            rotation_index=ctx.rotation_index,
            combos_per_run=ctx.settings.lane_company_combos_per_run,
        ),
        search_pages=ctx.settings.lane_search_pages,
        search_nets=hub_nets(
            ctx.facets.profile,
            ctx.settings.lane_search_hubs,
            rotation_index=ctx.rotation_index,
            combos_per_run=ctx.settings.lane_hub_combos_per_run,
        ),
        hub_distance_miles=ctx.settings.lane_hub_distance_miles,
        preference=ctx.preference,
        stored_posting_slugs=ctx.stored_posting_slugs,
    )


# The lane registry: the name a user writes in `settings.lanes_enabled` -> a factory for it. A
# MAPPING, so a second lane is one row here, and it is branch-FREE again: every factory takes
# exactly one `LaneContext`, so a lane needing a per-run value no other lane takes adds a FIELD
# to that dataclass rather than a keyword to one signature and an `if name == ...` beside it.
# That branch is what made this a shared registration surface every concurrent lane build had to
# edit; `LaneFactory` is now a checkable `Callable[[LaneContext], Lane]` rather than
# `Callable[..., Lane]`, so a factory whose signature does not match fails `mypy --strict`
# instead of failing at the call.
#
# A name in `lanes_enabled` with no row here is reported into `summary.errors` and skipped —
# never silently ignored, because a typo in config would then be indistinguishable from a lane
# that ran and found nothing, which is the exact absent-versus-zero confusion the acquisition
# tally exists to prevent.
#
# Registered is NOT enabled: `settings.lanes_enabled` is empty by default, so nothing in this
# map runs until an operator names it. Registration only makes a lane reachable.
LANE_FACTORIES: dict[str, LaneFactory] = {
    # `lane_search_pages` reaches hiring.cafe as of the SSR re-point (D-393): `&page=N` was
    # measured on 2026-08-31 to return a disjoint hit set, so the setting now buys real depth
    # here rather than promising depth the lane cannot deliver.
    HiringCafeLane.name: lambda ctx: HiringCafeLane(
        posting_budget=ctx.settings.lane_posting_budget,
        search_facets=ctx.facets.profile,
        search_pages=ctx.settings.lane_search_pages,
    ),
    # BOTH lanes now read `lane_search_pages`, through different URL builders: LinkedIn's
    # `start=` is a probed, working ITEM offset, while hiring.cafe's `&page=` is a page number
    # on the SSR surface D-393 approved. The older note here said hiring.cafe had no working
    # paging parameter; that was true of the retired `/jobs/*` form only.
    #
    # LinkedIn is still the only lane handed the MINED facets, and that reason is unchanged: the
    # trial record that prunes a barren mined term is this lane's own `keywords=` provenance
    # (`store.facet_queries`). Handing them to a lane whose acquisitions leave no such record
    # would buy searches nothing could ever measure or retire.
    LinkedInLane.name: _linkedin_lane,
    # Reads job-apps' discovery tree off the local disk (D-385). It takes neither the posting
    # budget nor the facets: there are no requests to bound, and the source is already a
    # filtered set rather than a search this lane composes. `facets` is still accepted by the
    # factory signature, which is what keeps every registration site uniform.
    JobAppsLane.name: lambda ctx: JobAppsLane(
        source_dir=ctx.settings.jobapps_discovery_dir,
        queue_dir=ctx.settings.jobapps_queue_dir,
        stored_posting_slugs=ctx.stored_posting_slugs,
    ),
    # Indeed takes NEITHER `lane_posting_budget` nor `lane_search_pages`, and both omissions are
    # deliberate. The budget bounds "JD-body requests one lane may make in a run", and this lane
    # makes zero — every body arrives inline with the search — so wiring it here would attach a
    # knob to a number that is always 0. `lane_search_pages` is shared with two lanes whose page
    # buys ~10 and ~150 listings against Indeed's 100, so this lane pages on its own ceiling
    # instead: an operator raising LinkedIn's depth must not silently multiply requests against
    # the one host whose approval rests on the volume staying small.
    IndeedLane.name: lambda ctx: IndeedLane(
        search_facets=ctx.facets.profile,
        search_pages=ctx.settings.indeed_search_pages,
        results_per_page=ctx.settings.indeed_results_per_page,
        target_countries=ctx.target_countries,
        preference=ctx.preference,
    ),
    # The JSON-LD resolver is the FIRST lane to read `ctx.pending_seeds`, and it takes no facet
    # at all — it resolves posting URLs other passes discovered rather than composing a search,
    # so there is no query for a target title to shape. It takes no `lane_posting_budget` either:
    # that setting is shared with two lanes whose request buys a whole company's bodies, where
    # one request here buys exactly one body, so the same number would mean a different cost.
    # Its three bounds are module constants sized against a measured per-posting cost, and
    # `lanes/jsonld.py` states what each is sized against.
    JsonLdLane.name: lambda ctx: JsonLdLane(
        ctx.pending_seeds, list_repos=ctx.settings.lane_github_lists
    ),
}

# The UA the lane fetcher sends by default. Not boardwatch's identifying UA, and NOT app
# impersonation: no lifted API key, no vendor app headers, no `verify=False`. What this is
# instead is an ordinary browser UA against an ordinary public web page, which is the same
# request a person opening that page makes.
#
# **The Indeed lane is the one exception, and it does NOT reach this constant.** That endpoint
# answers only to Indeed's own app credentials, which the owner approved on 2026-09-01
# (RETIREMENT-PLAN.md §6) and which `lanes/indeed.py` states plainly in its own docstring. It
# sends them PER REQUEST through `Fetcher.post_json(headers=...)`, so they reach that host and
# no other — this default stands unchanged for every other lane sharing the client.
_LANE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass
class TailoredLead:
    posting_id: int
    company: str
    title: str
    out_dir: Path
    pdf_built: bool
    # Threaded from the ranker's `RankedPosting` / `run_tailor`'s result rather than
    # re-derived later — they are already computed once here and the morning artifact
    # (P3 item 7) is the only other reader. `pdf_path` is the real compiled path, distinct
    # from `pdf_built`: the latter is a bool the funnel already carries, this is where it is.
    why: str = ""
    score: float = 0.0
    # The ranker's tier for this lead, so the morning artifact orders its list as the slate was.
    tier: int = 3
    pdf_path: Path | None = None
    # P4 item 6: this lead's keyword-coverage report, carried for the morning artifact and the
    # funnel's coverage summary. None when the measurement was unavailable — never a veto.
    coverage: CoverageReport | None = None
    # True when the JD-tailored PDF failed its compile/layout gate and this lead shipped the
    # untailored master résumé instead — `run_tailor`'s fail-safe fallback. Threaded from
    # `TailorResult.degraded` so a SYSTEMATIC degrade (every lead shipping generic while the run
    # still prints green) surfaces as a count on the run line, not only in the artifact meta.
    degraded: bool = False
    # T43. True for a review-lane lead delivered with no PDF: the tailor loop skipped the render
    # (`review_gate.lane` routed it to `_review` BEFORE the loop ran) rather than attempted and
    # failed it. Distinct from `degraded`, which always carries a real, if untailored, PDF — a
    # `pending_tailor` lead carries none.
    #
    # **THE DRAIN IS TWO COMMANDS, NOT ONE, AND THIS COMMENT USED TO NAME ONLY THE SECOND.**
    # Measured 2026-09-13 on three real pending-tailor leads: `boardwatch tailor run <id>` alone
    # renders the AUTHORED résumé, which does not fit `resume_max_pages`, so all three came back
    # `no shippable résumé PDF (tailored=page_limit_exceeded, untailored=page_limit_exceeded)` —
    # the path, not the lead. Projection is what fits the page budget, and `cli/projection_cmd.py`
    # says so in its own help: **`resume project --posting <id> --out <dir>` THEN
    # `tailor run <id> --resume <dir>/resume.projected.yaml`**, ~3.8 s + ~1.3 s. Either half
    # renders the fresh `resume_tailored` artifact row with no marker, which
    # `delivered_unapplied`'s recency ordering (`_supersedes`) picks up as the new winner with no
    # further code needed here — but only the pair produces one that ships.
    pending_tailor: bool = False


@dataclass
class PipelineSummary:
    """What one pipeline run did, per stage.

    Counts are what the funnel artifact (P0 item 1) reads; it is deliberately a plain
    dataclass so that writer needs no new query.

    `errors` is every non-fatal problem, for the ledger and the operator. `fatal` is the one
    thing that makes the RUN a failure. They are separate on purpose: with 85 watched boards a
    few dead ones are the documented norm, and `boardwatch scan` already treats them as
    success. If a single unreachable board made the daily driver exit non-zero, the exit
    status would be 1 every day and would stop carrying any information — which is precisely
    the signal destruction the run ledger exists to prevent.
    """

    run_id: int
    fresh_hours: int | None = None
    no_fresh_postings: bool = False
    scan_postings_seen: int = 0
    scan_open_postings: int = 0
    scan_boards_failed: int = 0
    board_moves: list[str] = field(default_factory=list)
    scan_boards_complete: int = 0
    # Net intake this run. Surfaced on the CLI summary line because "0 new across the whole
    # corpus" is the likeliest failure of a system left unattended for weeks: a provider that
    # returns an empty-but-`complete` listing is NOT a scan outage (is_systemic_scan_outage
    # stays False on unchanged/complete > 0) and yields zero leads with no fatal, so the number
    # has to be visible rather than buried in `evaluated: 0`.
    scan_new: int = 0
    scan_closed: int = 0
    # T39. Boards whose `complete` snapshot listed ZERO postings for a board that still held
    # open ones, so `apply_board`'s guard refused to close it (`scan.apply
    # ._empty_complete_is_evidence_of_nothing`). Before this it reached only `boardwatch scan`'s
    # own console line — a pipeline run's log and funnel artifact carried no trace of the guard
    # ever firing. Slugs, not a count, for the same reason `ScanSummary.empty_complete_guarded`
    # is: "which board" is the operator's first question.
    scan_empty_complete_guarded: list[str] = field(default_factory=list)
    evaluated: int = 0
    # The ranker's whole population accounting, not just what it showed. `shortlisted` alone
    # is capped at --top and so measures the flag rather than the funnel; the considered count
    # and the four hidden buckets are what let the funnel's shortlist stage reconcile.
    #
    # None until the ranker actually runs, and NOT a zeroed instance: a fatal scan outage and a
    # missing profile both return before it. A default of considered=0 made the artifact report
    # 0 in / 0 out on those runs and, because the stage is no longer `derived`, list it among
    # the stages whose balance could have failed — asserting the ranker ran and accounted for
    # everything when it never executed.
    shortlist: ShortlistCounts | None = None
    tailored: list[TailoredLead] = field(default_factory=list)
    tailor_failed: int = 0
    # The posting_id of every candidate that failed to tailor, alongside the count above.
    # Threaded through so the cohort-completeness guard (P3 item 9) can reconcile by ID SET
    # against `ranked.visible`, rather than by count — a count identity balances even when one
    # candidate vanished and another was double-counted; an ID-set difference cannot.
    tailor_failed_ids: list[int] = field(default_factory=list)
    # The subset of `tailor_failed_ids` the résumé gate refused DETERMINISTICALLY
    # (`LeadArtifactError`), which is what earns a permanent `skipped` disposition. An
    # unclassified failure is excluded on purpose: it may be transient, and a permanent
    # disposition on a transient fault silently deletes a real lead (P6 slice 2).
    unshippable_ids: list[int] = field(default_factory=list)
    # Every Tier-B rewrite row across all leads this run — the fabrication counters (P0 item 8)
    # are folded from these. Empty when LLM tailoring is off, which is an honest zero.
    rewrite_rows: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    fatal: str | None = None
    # Whether this run's TERMINAL STATUS reached the store — `True` only when `finish_run`
    # returned without raising, so `runs.status` and `finished_at` are durable. `False` is the
    # safe default and is what a run that never reached the finalize block honestly reports:
    # the row is still `running`, only the next run's reaper will close it, and the heartbeat
    # gate below withholds the ping on exactly that state. A run whose bookkeeping did not
    # land is not a run the dead-man's switch may call successful.
    terminal_status_persisted: bool = False
    # Where the per-run funnel artifact landed (P0 item 1). None only when writing it failed,
    # which is reported to the console and never allowed to fail the run.
    funnel: WrittenArtifact | None = None
    # Where the per-run morning artifact landed (P3 item 7). Same fail-safe as `funnel`: a
    # reporting failure is swallowed and reported to the console, never allowed to fail the run.
    # `None` here withholds the heartbeat, exactly as a `None` funnel does — the digest is where
    # this run's alerts are delivered, so a run that could not write one warned nobody.
    morning: WrittenArtifact | None = None
    # D-274. This run's board-coverage report, loaded ONCE in the finally block and shared by
    # both artifacts. `None` means the load failed (reported to the console), never that
    # coverage is zero.
    board_coverage: BoardCoverageReport | None = None
    # T361. What that load cost, in seconds. It runs before the funnel (so the funnel and the
    # morning file share one object) and inside the `finalize` mark; the funnel's section table
    # carries it so every section's cost sits in one place. `None` when it was not timed.
    board_coverage_seconds: float | None = None
    # P6 slice 2: postings moved onto a canonical job this run, and the groups left ungrouped.
    # Refusals are carried rather than dropped — a refusal that is invisible is a leak in the
    # same way an unlistable suppression is.
    regrouped: int = 0
    # P6 item 6. `None` means the shortlist was NOT probed, which is not the same as "probed and
    # none were dead" — the D-022/D-023 rule. A run with no prober reports the check as
    # unmeasured rather than claiming a clean liveness result it never took.
    liveness_checked: int | None = None
    liveness_dead: int | None = None
    liveness_unknown: int | None = None
    # A SUBSET of `liveness_unknown`, not a fourth partition member: these were gone-statuses
    # forgiven for arriving through a redirect. Counted separately because a rise here with
    # `liveness_dead` at 0 is the signature of the detector being disarmed rather than of a
    # healthy corpus.
    liveness_gone_after_redirect: int | None = None
    # D-665. `None` when the strikes were not written, never 0.
    liveness_struck: int | None = None
    liveness_closed: int | None = None
    liveness_strikes_cleared: int | None = None
    # The postings withheld as gone, kept by ID rather than by count so the cohort guard can
    # reconcile SETS. They are not tailor failures and not leads; they never entered the loop.
    dead_lead_ids: list[int] = field(default_factory=list)
    # T453: shortlisted postings the rules reject on the text their live page carries today. Its own
    # terminal state, never folded into `dead_lead_ids`: the job is open. `swept` counts the ones
    # the death probe's pages gave, which were on nobody's shortlist. None when nothing was probed.
    live_text_rejected_ids: list[int] = field(default_factory=list)
    live_text_swept: int | None = None
    # P5a — the run-scoped projection verdict. Decided by the `--project` preflight, and re-decided
    # only if a RUN-SCOPED cause surfaces later inside the per-lead loop: `select()` raises
    # `PINNED_SET_COMPILE_FAILED`, `PINNED_SET_EXCEEDS_BUDGET` and `COMPILE_INFRASTRUCTURE_FAILURE`
    # while building one lead, and all three are run-invariant, so the run's verdict is what they
    # change — never one lead's outcome.
    #
    # `None` means the flag was NOT passed, which is not the same as `AVAILABLE`: a run that never
    # asked has no verdict to report, and defaulting to `AVAILABLE` would claim a resolve that
    # never happened. Anything other than `AVAILABLE` is accompanied by `fatal`, so the two can
    # never disagree about whether the run delivered.
    #
    # This enum member — never the `fatal` STRING — is the typed cause. Nothing classifies a
    # projection failure by matching that message.
    projection_availability: ProjectionAvailability | None = None
    # Per-lead projection outcomes, one increment per attempted lead. A `Counter`, deliberately
    # left EMPTY rather than pre-seeded with a zero per member: an outcome that never occurred is
    # ABSENT, not zero, so a reader can omit a funnel stage entirely instead of printing a row of
    # zeros for a bucket nothing reached.
    projection_outcomes: Counter[ProjectionLeadOutcome] = field(default_factory=Counter)
    # The postings whose PROJECTION failed, kept by ID beside the counter above for the same reason
    # `dead_lead_ids` is: the cohort guard reconciles SETS. A THIRD terminal state, exactly like a
    # withheld-as-gone lead — not a lead, and deliberately not a `tailor_failed`: the tailor stage
    # never ran for these, so folding them into that count would make it a lie and would hide the
    # projection drops inside a bucket whose reason names the wrong stage.
    #
    # They earn no `skipped` disposition either. Only a refusal the RÉSUMÉ earned is permanent
    # (`LeadArtifactError.is_deterministic`); a projection that could not be built is the owner's
    # bundle or the machine, and burying the lead for it would delete an opportunity that
    # tomorrow's run would have built.
    projection_failed_ids: list[int] = field(default_factory=list)
    execution_deferred_ids: list[int] = field(default_factory=list)
    execution_deferred_after_projection: int = 0
    # Posting ids the final-eligibility judge persisted `ineligible` for this run and the
    # stage therefore removed from the slate (`GateStageResult.excluded_ids`). A FIFTH terminal
    # state beside lead / render failure / withheld-dead / projection-refused: the lead never
    # entered the tailor loop, so it is subtracted from the cohort and from `renderable`, never
    # folded into either of those counts. Run 5 (2026-09-05), the first run on which the judge
    # worked, went fatal — "cohort incomplete: 10 shortlisted candidates unaccounted" — because
    # its 10 rejections were in no terminal state the guard knew.
    gate_excluded_ids: list[int] = field(default_factory=list)
    # One entry per enabled lane that RETURNED a result (JD-acquisition spec §4). Empty is the
    # default and means no lane ran — `settings.lanes_enabled` ships `()`. A lane that RAISED is
    # absent here and named in `errors` instead, which is the honest pair: it produced no counts,
    # and an entry of zeros would claim it attempted work and recovered nothing.
    lanes: list[LaneReport] = field(default_factory=list)
    # D-325. What the measured-death sweep did to the postings no board scan enumerates.
    # `None` means the sweep did NOT run — no prober, or it raised — which is not the same as a
    # sweep that closed nothing. `closed = 0` is in fact the EXPECTED reading: sensitivity is
    # 6.7% against a control of proven-closed postings, so a zero here is weak evidence about
    # the class and must not be read as one.
    death_probe: DeathProbeReport | None = None
    # T96. What the Greenhouse application-form sweep did for the leads this run delivered.
    # `None` means the sweep did NOT run — no fetcher was supplied, the budget is 0, or it
    # raised — which is not the same as a sweep that found no candidates. The sweep is the only
    # reader of a requirement that is on the FORM and not in the frozen JD, so a block of zeros
    # here would claim the delivered slate was asked about when nobody asked.
    form_questions: FormQuestionSweep | None = None
    # The résumés rendered for released review-lane stubs. `None` means the sweep did not run.
    resume_sweep: ResumeSweepCounts | None = None
    # T110 — B8's volume cohort, as the funnel published it. Set by `_emit_funnel` so the alert
    # below and the artifact report ONE number; `None` means the funnel was not collected (it
    # raised and the caller stayed fail-open, D-287), which is silence about the lane rather
    # than a reading of zero.
    apply_lane: ApplyLaneCohort | None = None
    # The judge-cleared, never-delivered population, as the funnel read it. Set by `_emit_funnel`,
    # like `apply_lane`, so the buried alert reuses the funnel's read (a full scan of the gate
    # rows) instead of paying for a second one; `None` when the funnel was not collected.
    buried: BuriedLeads | None = None
    # T137. The run's identity read ONCE before ranking, and how the run was executed — both by
    # `_capture_run_start`, both `None` when that read failed: reporting only, so a failure costs
    # the section and never the run.
    start_identity: RunIdentity | None = None
    provenance: ExecutionProvenance | None = None
    # T137. The manifest fields that moved between `start_identity` and the funnel's END reading,
    # as the funnel published them. Set by `_emit_funnel`, like `apply_lane`, so the alert and the
    # artifact report one answer; `None` when the funnel was not collected or drift not measured.
    identity_drift: tuple[str, ...] | None = None
    # T203. The funnel's cross-checks whose two counts differ, as the funnel published them. Set by
    # `_emit_funnel`, like `identity_drift`, so the alert and the artifact report one answer; `None`
    # when the funnel was not collected.
    cross_check_disagreements: tuple[CrossCheck, ...] | None = None
    # T185 (DESIGN-T183 A2). The ranker's and the review gate's tenant-assumption tallies, set
    # where each gate runs; `None` where it did not, which the funnel reports as unmeasured.
    tenant_ranker: TenantAssumptionTally | None = None
    tenant_review: TenantAssumptionTally | None = None
    # D-674's share, as the ranker tallied it, and the post-gate cut the tally cannot see. Both
    # feed `rank.direct_share.attribute`; `None` / empty where the ranker did not run.
    direct_share_tally: DirectShareTally | None = None
    # The routes that tally classified with, so every later count of this run routes a link by
    # the same file the ranker read, not by an edit made mid-run.
    direct_routes: ApplyRoutes | None = None
    # posting id -> the employer link a link step wrote for it AFTER the ranker classified it
    # (D-689, D-690). The funnel counts the delivered leads this re-routed (`relinked`).
    relinked_urls: dict[int, str] = field(default_factory=dict)
    beyond_slate_ids: list[int] = field(default_factory=list)
    # The jobs a judge has cleared that this run did not deliver, best first (T489). None on a run
    # that never ranked, which leaves the page's list of older jobs as the last run wrote it.
    waiting_ids: list[int] | None = None
    # Wall clock per stage, in the order the stages ran, filled in by `_StageClock` below.
    # Empty means the run never reached its first mark; the funnel reports that as timed-with-
    # no-boundary rather than as untimed, which is `None` and is what a pre-D-343 artifact has.
    stage_durations: list[StageDuration] = field(default_factory=list)
    # T42 — the headless final-eligibility-gate judge stage. All-zero is the honest reading
    # both when `gate.enabled` is False and when it is True but nothing needed judging; which
    # of those it was is `settings.gate.enabled` itself, read separately by whatever renders
    # this (mirrors `death_probe`'s `None`-means-unmeasured split living one level up).
    gate_judged: int = 0
    gate_eligible: int = 0
    gate_ineligible: int = 0
    gate_uncertain: int = 0
    # BATCHES that failed open (D-074), not items — see `llm.gate_judge.GateStageResult`.
    gate_failed_open: int = 0
    # T63 — leads that survived liveness and the gate but ranked BEYOND the delivered slate, so
    # `gate.depth` had them judged and this run cut them before the lane split. Always 0 unless
    # `gate.depth > top_n`. They are NOT a loss: no `seen` row is written for them, so they rank
    # again next run — and a `depth` lead the judge cleared ranks in tier 1 there, which is the
    # queue this knob exists to drain.
    gate_beyond_slate: int = 0
    # T107 — the gate stage's item- and field-level coverage, which the batch count above
    # cannot see. All-zero is the honest reading when `gate.enabled` is False, exactly as the
    # four counts above it are; the funnel omits the whole block in that case. See
    # `llm.gate_judge.GateStageResult` for what each one is measured against — in particular
    # that answer coverage is read against `gate_sent`, never against `gate_candidates`.
    gate_candidates: int = 0
    gate_cached: int = 0
    gate_sent: int = 0
    gate_missing_items: int = 0
    gate_refused_items: int = 0
    gate_seniority_answered: int = 0
    gate_seniority_unclear: int = 0
    gate_seniority_unreadable: int = 0
    gate_seniority_skipped: int = 0
    gate_readings_absent: int = 0
    # T113 — the standing-queue refresh. All-zero when `gate.refresh_budget` is 0; the funnel
    # reads the budget beside them, so "off" and "nothing was stale" do not read alike. `None`
    # when an armed refresh raised: nothing was measured, and a 0 would claim the backlog was
    # empty. See `llm.gate_judge.GateRefreshResult` for what each one is measured against.
    gate_refresh_candidates: int | None = 0
    gate_refresh_sent: int | None = 0
    gate_refresh_pending_after: int | None = 0
    # The gate backlog: in-field postings below the judged slate with no current reading. All-zero
    # when `gate.backlog_budget` is 0, `None` when an armed pass raised — the refresh's split
    # exactly. See `llm.gate_judge.GateBacklogResult`.
    gate_backlog_candidates: int | None = 0
    gate_backlog_unjudgeable: int | None = 0
    gate_backlog_sent: int | None = 0
    gate_backlog_judged: int | None = 0
    gate_backlog_eligible: int | None = 0
    gate_backlog_ineligible: int | None = 0
    gate_backlog_uncertain: int | None = 0
    gate_backlog_failed_open: int | None = 0
    gate_backlog_breaker_skipped: int | None = 0

    @property
    def leads_with_pdf(self) -> int:
        return sum(1 for lead in self.tailored if lead.pdf_built)


class _StageClock:
    """Wall clock between pipeline stage boundaries.

    Boundaries, not wrappers. Wrapping each stage in a context manager would mean reindenting
    the whole pipeline body and would still lose the cost of a stage that `return`s early;
    marking after each stage costs one line per stage and charges any unmarked work to the
    next mark, so consecutive durations sum to the run and an unaccounted block is a visible
    row rather than a missing total.

    `perf_counter`, not `utcnow`, for the same reason `scan/workers.py` uses it: these are
    durations, and a wall-clock subtraction is wrong across an NTP step.
    """

    def __init__(self, on_mark: Callable[[str, float], None] | None = None) -> None:
        self._last = perf_counter()
        self.durations: list[StageDuration] = []
        self._on_mark = on_mark  # the live run status (T287)

    def mark(self, name: str, *, console: Console | None = None) -> None:
        """Close the stage that just ended. `name` names the work BEHIND this boundary."""
        now = perf_counter()
        duration = StageDuration(name=name, seconds=now - self._last)
        self.durations.append(duration)
        self._last = now
        if self._on_mark is not None:
            self._on_mark(name, duration.seconds)
        if console is not None:
            console.print(
                f"  tail {name} → {utcnow().isoformat()} UTC · {duration.seconds:.3f}s",
                markup=False,
            )


def _lane_fetcher(settings: Settings) -> Fetcher:
    """The lane's own `Fetcher`, carrying a browser UA, kept SEPARATE from the scan's.

    Two instances rather than one client with a swapped header, because the six ATS providers
    keep the honest identifying UA: that is the D22 politeness contract, and an aggregator's
    edge behaviour is no reason to stop identifying ourselves to boards that answer us honestly.

    T41 (D-475) moved per-host pacing off the `Fetcher` instance onto a registry shared by
    every `Fetcher` in the process (`politeness.HostPacing`), so these two instances now pace
    a host they both reach TOGETHER — only the client (and its UA) stays separate. What that
    closes was smaller than the prior docstring here estimated: the only shared-host traffic
    is `lanes/hiringcafe.py`, which issues one GET per admitted board straight to the
    provider's own board URL — 94 of them in run 3 (greenhouse 40, ashby 44, lever 10), inside
    a 346 s fetch window. The scan's own time on those same three hosts was 90.0 s / 10.1 s /
    12.0 s, so at `per_host_delay_seconds` 1.0 the two INDEPENDENT instances could put at most
    2 requests in flight and 2 req/s onto whichever one of those hosts the two windows
    intersected on — an exposure of at most ~90 s on one host per run, not the lane stage's
    full 352 s. It is shared now regardless of the size of the prior gap.

    **THE HIRING.CAFE LANE DOES TARGET A PROVIDER HOST**, and the two halves that raised are
    answered separately, as before.

    * IDENTITY is preserved outright. That lane restores `politeness.identifying_user_agent()`
      per request for a provider board (`Fetcher.get(headers=...)`), so a board that answers us
      honestly still gets the honest UA. D22 is unweakened; only the aggregator sees the
      browser UA, which is what D-369 bought it.
    * PACING is now shared per process, which closes the window SP2 opened when it put the
      lane stage on a background thread overlapping the whole board scan (T37 keeps that
      overlap deliberately — the fetch overlap is the entire prize). Within the lane stage the
      contract was always unchanged, because one `Fetcher` serves every lane and its per-host
      lock is held for each request's full duration.
    """
    return Fetcher(settings, user_agent=_LANE_USER_AGENT)


def _rotation_index(engine: Engine, run_id: int) -> int:
    """This run's position in the hub-net rotation. **The run's OWN id, not its date.**

    It was the persisted UTC date ordinal, and a calendar stride is wrong here in two ways that
    only appear off the daily path. **Two runs on one day drew the IDENTICAL slice** and the
    second paid full price for cells the first had just fetched -- and runs here are on demand,
    with the 04:00 schedule only a fallback, so several runs a day is the normal case during a
    session. Worse, on any REGULAR non-daily cadence the reachable window starts are the
    multiples of `gcd(stride * combos_per_run, len(matrix))`, so a user running weekly would
    search a fixed subset of their matrix **forever**, with nothing anywhere reporting it.

    A run counter removes both: the window advances exactly once per run, whatever the calendar
    does. `run_id` is monotonic, so consecutive runs step by exactly `combos_per_run`; a gap
    (a crashed run that took an id) only makes the stride irregular, which broadens coverage
    rather than narrowing it -- the starvation above needs a CONSTANT stride. It is still read
    off the run row, which is the reproducibility the old docstring actually argued for; the
    date was never the load-bearing part.
    """
    # D-670: a scoped pass searches no lane cells, so it consumes no rotation slot. Neither does
    # an upkeep run: the résumé sweep makes one after most nightlies, a CONSTANT stride of two.
    with engine.connect() as conn:
        skipped = conn.execute(
            select(func.count()).select_from(runs).where(
                runs.c.id <= run_id,
                or_(runs.c.incremental.is_(True), run_kind() == "maintenance"),
            )
        ).scalar_one()
    return run_id - int(skipped)


@dataclass(frozen=True)
class _LaneFetch:
    """One lane's finished network half, held from the fetch phase to the serial apply phase.

    Carries the `Lane` itself and not just its name: `_apply_lane` needs the object to build the
    report, and re-resolving it from `LANE_FACTORIES` at the apply site would construct a SECOND
    lane whose context and admission budget are not the ones the fetch actually ran under.

    `_FetchedLane`, the per-lane payload, is defined below beside the fetch half that produces it.
    """

    name: str
    lane: Lane
    fetched: _FetchedLane


def _fetch_lanes(
    engine: Engine, settings: Settings, run_id: int, *, console: Console | None = None
) -> tuple[list[_LaneFetch], list[str]]:
    """Set the stage up and run every enabled lane's PACED NETWORK half. **Writes nothing.**

    The read half of `_run_lanes`, split out by T37 so it can run on the background thread SP2
    introduced while the apply half stays on the pipeline's single writer thread. Everything here
    is a short read or a network request; the only lasting effect is the `_LaneFetch`es returned.

    **A lane may never fail the run.** A lane is additive breadth: the corpus without it is
    exactly the corpus this pipeline has always ranked, so the fail-safe direction is open — the
    same direction an unreachable board already gets, and for the same reason. An aggregator
    that is down, has moved its markup, or has started refusing us must cost the run its extra
    reach and nothing else. The catch is therefore broad and per LANE, so one lane's failure
    does not take a second lane's results with it.

    The failure is still LOUD: it lands in `summary.errors`, which the run row persists and the
    CLI prints, and the lane is absent from the reported list rather than present with zeros.
    """
    errors: list[str] = []
    if not settings.lanes_enabled:
        # No client is constructed at all on the default path, so a run with lanes off opens no
        # extra connection pool and sends nothing anywhere.
        return [], errors
    # Read ONCE for the stage, not once per lane: it is the same profile for every lane, and a
    # second read could only differ by racing a `profile set` mid-run.
    facets = _lane_facets(engine)
    # Same rule, same reason, for the company axis: one ring for the stage, so every lane that
    # builds cells this run rotates over the identical list. Read even when no lane is armed for
    # cells -- it is one indexed select over ~450 rows, and branching on a Settings value here
    # would put the knob in two places.
    with engine.connect() as conn:
        watched_companies = watched_company_names(conn)
        profile_row = get_profile(conn)
    target_countries = () if profile_row is None else tuple(profile_row.target_countries_json)
    preference, preference_problems = lane_preference(profile_row, settings)
    errors.extend(preference_problems)
    # ONE fetcher for the whole stage. Pacing is per-host inside it, so lanes on different hosts
    # do not block each other, and two lanes that ever shared a host would correctly serialize.
    fetcher = _lane_fetcher(settings)
    # Built ONCE for the stage, from values that are already fixed for the run. Every factory
    # takes this and nothing else, which is what keeps the registry a mapping with no branch.
    #
    # `pending_seeds` is a closure over `engine`, not a connection: a lane's `collect` runs in a
    # fetch worker, and this read has to open and close its own short transaction there rather
    # than hold one across a lane's whole network phase. It is READ-ONLY by construction — the
    # write half is `LaneResult.discovered_seeds`/`seed_attempts`, persisted below in the serial
    # apply phase, so `apply_board` stays the single writer.
    def pending_seeds(
        *,
        hosts: frozenset[str],
        host_suffixes: frozenset[str] = frozenset(),
        max_attempts: int,
        limit: int,
    ) -> tuple[LaneSeed, ...]:
        with engine.begin() as conn:
            return unresolved_seeds(
                conn,
                hosts=hosts,
                host_suffixes=host_suffixes,
                max_attempts=max_attempts,
                limit=limit,
            )

    # Same shape as `pending_seeds`: a read-only closure that opens its own short connection.
    def stored_posting_slugs(provider: str, posting_ids: Collection[str]) -> Mapping[str, str]:
        with engine.connect() as conn:
            return posting_slugs(conn, provider=provider, posting_ids=posting_ids)

    context = LaneContext(
        settings=settings,
        facets=facets,
        rotation_index=_rotation_index(engine, run_id),
        watched_companies=watched_companies,
        target_countries=target_countries,
        pending_seeds=pending_seeds,
        stored_posting_slugs=stored_posting_slugs,
        preference=preference,
    )

    # Lanes are RESOLVED before anything is submitted, so an unregistered name is reported
    # without a worker ever being started for it, and the resolved order is the one
    # `lanes_enabled` declares.
    progress = StageProgress("lanes fetched", len(settings.lanes_enabled), console=console)
    resolved: list[tuple[str, Lane]] = []
    for name in settings.lanes_enabled:
        factory = LANE_FACTORIES.get(name)
        if factory is None:
            registered = ", ".join(sorted(LANE_FACTORIES)) or "none"
            errors.append(f"lane {name}: not a registered lane (registered: {registered})")
            progress.advance(item=name)
            continue
        try:
            resolved.append((name, factory(context)))
        except Exception as exc:  # noqa: BLE001 - additive breadth never fails the run
            errors.append(f"lane {name}: collection failed: {type(exc).__name__}: {exc}")
            progress.advance(item=name)
    if not resolved:
        progress.finish()
        return [], errors

    # PARALLEL fetch, and NOTHING ELSE. The apply half is `_apply_lanes`, on the CALLING thread.
    # The comment this replaces promised "PARALLEL fetch, SERIAL apply" and was made false by
    # SP2, which put `_run_lanes` — both halves — on a daemon thread overlapping the board scan,
    # so `apply_board` was reached from two threads at once. Serial with respect to EACH OTHER
    # was never the property that mattered; serial with respect to the COORDINATOR is (T37).
    #
    # `max_workers` is the lane count and is deliberately NOT a setting. It is bounded by
    # `LANE_FACTORIES` (two today), the per-host pace — not the worker count — is what limits
    # request rate, and a knob here would imply a tuning decision that does not exist.
    #
    # What this buys is bounded by the SLOWEST lane, not divided by the lane count: run 129's
    # lanes issued ~85 requests to hiringcafe and ~166 to linkedin, so the pacing floor moves
    # from their sum to their max and a third lane would be nearly free behind linkedin. The
    # apply half does not move at all. Do not expect a speedup proportional to lanes.
    fetched: dict[str, _FetchedLane] = {}
    with ThreadPoolExecutor(max_workers=len(resolved)) as pool:
        future_map = {
            pool.submit(_fetch_lane, engine, settings, lane, fetcher): name
            for name, lane in resolved
        }
        for future in as_completed(future_map):
            name = future_map[future]
            try:
                fetched[name] = future.result()
            except Exception as exc:  # noqa: BLE001 - additive breadth never fails the run
                # Same message as the factory site above: a lane whose FETCH raised is reported
                # and absent from `reports`, never present with zeros.
                errors.append(f"lane {name}: collection failed: {type(exc).__name__}: {exc}")
            progress.advance(item=name)
    progress.finish()

    # Back into `lanes_enabled` order HERE, before anything is applied, rather than reordering
    # the reports afterwards. `as_completed` yields by completion, so applying in that order
    # would make the funnel's lane list AND the error list depend on which aggregator answered
    # first — a diff in every artifact for no reason, and a fixture that passes or fails by race.
    return [
        _LaneFetch(name=name, lane=lane, fetched=fetched[name])
        for name, lane in resolved
        if name in fetched
    ], errors


def _apply_lanes(
    engine: Engine, run_id: int, fetches: Sequence[_LaneFetch]
) -> tuple[list[LaneReport], list[str]]:
    """Land every fetched lane, one at a time, on the CALLING thread. **The only lane writer.**

    Split out of `_run_lanes` by T37, and the split is the fix rather than a tidy-up. SP2 moved
    the whole stage onto a daemon thread that overlaps the board scan, which left `apply_board`
    being called from TWO threads at once — this stage's and the scan coordinator's. `apply_board`
    opens a DEFERRED transaction and READS before it writes, so a lane commit landing in the gap
    between the coordinator's read snapshot and its first write fails that write with
    `SQLITE_BUSY_SNAPSHOT` — surfaced by the driver as `database is locked` — IMMEDIATELY, without
    ever consulting `busy_timeout`, because no amount of waiting makes a stale snapshot writable.
    Run 3 discarded a whole fetched Workday board that way. Raising the timeout cannot fix it;
    removing the second writer does, which is what calling this at the JOIN site achieves.

    Every failure is RETURNED, never raised: one lane's broken apply must not take another's
    results with it, and a lane may never fail the run.
    """
    reports: list[LaneReport] = []
    errors: list[str] = []
    for fetch in fetches:
        name, lane = fetch.name, fetch.lane
        try:
            report, seed_refusal = _apply_lane(engine, lane, fetch.fetched, run_id)
            reports.append(report)
            # The unroutable-seed refusal, RETURNED from the write rather than written to
            # `errors_json` directly (mirrors `_resolver_error_note`). Reaches this list on a
            # clean apply; a failed apply raises below and is itself reported.
            if seed_refusal is not None:
                errors.append(seed_refusal)
        except _LaneSeedPersistFailed as exc:
            # Apply landed; only the seed drain broke. Named as its own phase so an operator is
            # not sent to the apply path for a persistence fault.
            errors.append(f"lane {name}: seed persistence failed: {exc.cause!r}")
        except _LaneApplyFailed as exc:
            # The apply PHASE: `_LaneApplyFailed` carries the apply failure as the primary cause
            # even when the seed persistence beside it also failed (D-418), so this repr names
            # the phase that actually broke rather than a masking persistence error.
            errors.append(f"lane {name}: apply failed: {exc.cause!r}")
            # The seed drain runs even on a failed apply, so a refusal it produced must still
            # surface -- carried on the exception because the clean-apply return that appends it
            # never happened here.
            if exc.seed_refusal is not None:
                errors.append(exc.seed_refusal)
        except Exception as exc:  # noqa: BLE001 - one lane's apply must not take another's
            # Any OTHER post-fetch failure (neither typed phase): still reported, still
            # non-fatal, named as the apply phase because that is the dominant post-fetch write.
            errors.append(f"lane {name}: apply failed: {exc!r}")
        # A resolver that crashed on a seed is returned for charging in `_persist_seed_work`
        # (charged unless that persistence itself fails), but that crash is otherwise durable
        # ONLY in `runs.errors_json`, which no operator surface queries.
        # Surfaced HERE, from the returned `LaneResult`, so it reaches the returned errors --
        # which become `summary.errors` (the morning digest, the console) and `stage_errors`
        # (`runs.errors_json`, via `finish_run`). On BOTH the clean-apply and failed-apply
        # paths, because `_persist_seed_work` charged the crash in either case.
        note = _resolver_error_note(name, fetch.fetched.result)
        if note is not None:
            errors.append(note)
        # A producer that dropped a MALFORMED seed URL before it could reach `record_seeds`.
        # Surfaced from the returned `LaneResult` on BOTH paths (like the resolver-crash note):
        # a producer's refusals are a fetch-phase fact, independent of whether the apply landed.
        refused = _refused_seed_note(name, fetch.fetched.result)
        if refused is not None:
            errors.append(refused)
        # EVERY search failing after its first page (T144). The lane used to RAISE here, which
        # was loud but discarded every first page; it now keeps them, and this line keeps the case
        # exactly as loud. One search losing a later page among healthy ones adds NO line: it says
        # nothing about the host, and is recorded in the funnel's `search_outcomes` only.
        degraded = _degraded_search_note(name, fetch.fetched.result)
        if degraded is not None:
            errors.append(degraded)
    return reports, errors


def _run_lanes(
    engine: Engine, settings: Settings, run_id: int, *, console: Console | None = None
) -> tuple[list[LaneReport], list[str]]:
    """Run every enabled lane end to end — fetch them, then land them — on the CALLING thread.

    Both halves in one call, which is what the `skip_scan` path (no scan to overlap) and the
    lane-stage tests want. The OVERLAPPED path deliberately does not use this: it calls
    `_fetch_lanes_stage` on the background thread and `_apply_lanes` at the join, so that the
    store keeps exactly one writer while the scan is running (T37).
    """
    fetches, errors = _fetch_lanes(engine, settings, run_id, console=console)
    reports, apply_errors = _apply_lanes(engine, run_id, fetches)
    return reports, [*errors, *apply_errors]


def _fetch_lanes_stage(
    engine: Engine, settings: Settings, run_id: int, *, console: Console | None = None
) -> tuple[list[_LaneFetch], list[str], float]:
    """Entry point for the lane stage's ONE background thread (SP2), started as soon as the
    run row exists so its network work overlaps the board scan instead of paying for both
    serially — the lanes touch hosts the scan never does.

    **It runs the FETCH half only (T37).** SP2 ran the apply here too, which put a second writer
    on the store beside the scan's own `apply_board` and cost run 3 a whole board; `_apply_lanes`
    says exactly how. The apply now happens at the join site, on the pipeline's one writer thread.

    `_fetch_lanes` already turns a per-lane failure into a returned error string and never raises
    for one; what it does NOT guard is its own setup (`_lane_facets`, `watched_company_names`,
    building the lane `Fetcher`) — on the main thread an exception there would abort the run
    like any other stage's, but here it would run on a background thread and vanish silently
    unless caught. So it is caught here and turned into a lane error like any other, which is
    the same "a lane may never fail the run" contract extended to cover the stage's own setup.

    Timed independently of `_StageClock`: once this overlaps the scan, `stage_durations["lanes"]`
    is the residual join wait PLUS the serial apply, and the elapsed time returned here is the
    fetch half of the answer to "how long did the lane stage actually take". The join site adds
    its apply time to this before carrying the total onto every `LaneReport` this run produced
    (`PipelineSummary.lanes`), since a stage-level number has nowhere else to live without a
    second, parallel bookkeeping structure.
    """
    started = perf_counter()
    try:
        fetches, errors = _fetch_lanes(engine, settings, run_id, console=console)
    except Exception as exc:  # noqa: BLE001 - the lane stage may never fail the run
        return [], [f"lanes: stage failed: {exc!r}"], perf_counter() - started
    return fetches, errors, perf_counter() - started


def _lane_facets(engine: Engine) -> LaneFacets:
    """The run's two facet sources: the user's stated targets, and the ones her outcomes support.

    An absent profile is every store before onboarding runs, and an absent one yields NO facets
    rather than an error: a lane is additive breadth, so it must still run unfaceted, exactly as
    it did before the facet existed. `getattr` matches `rank.heuristic`'s read of the same
    column, which is nullable.

    Mining runs on the SAME connection and is evidence-gated end to end, so a store with no
    delivered leads yields no mined facets and the lanes ask exactly what they asked before.
    Three reads, in the order the two rules need them: what the profile asks for, what the
    delivered leads support, and — for those candidates only — what each has already bought.
    """
    cutoff = utcnow() - timedelta(days=MINED_FACET_WINDOW_DAYS)
    with engine.connect() as conn:
        row = get_profile(conn)
        profile = role_facets(getattr(row, "target_titles_json", None)) if row is not None else ()
        candidates = mined_facet_candidates(delivered_postings(conn, since=cutoff), profile)
        if not candidates:
            return LaneFacets(profile=profile)
        # Built by the lane's own request builder rather than reassembled here, so the string a
        # trial is looked up under is byte-identical to the one the lane would request. A second
        # statement of that URL shape here could drift from the first without failing anything.
        urls = dict(zip(candidates, search_urls(candidates), strict=True))
        by_url = facet_trials(conn, tuple(urls.values()), since=cutoff)
        trials = {term: by_url[url] for term, url in urls.items() if url in by_url}
    return LaneFacets(profile=profile, mined=surviving_mined_facets(candidates, trials))


def _collect_lane(
    engine: Engine, settings: Settings, lane: Lane, fetcher: Fetcher, run_id: int
) -> LaneReport:
    """Drive ONE lane end to end: fetch it, then land what it collected.

    Both halves in one call, on the calling thread. `_run_lanes` does NOT use this — it needs the
    halves apart, so it can overlap the fetches and keep the applies serial. This stays because a
    single lane driven start to finish is still the honest unit for a caller with one lane, and
    because it is the seam the lane-stage tests exercise directly.

    The substance lives in the two halves: `_fetch_lane` owns the admission closure and the
    concurrency argument, `_apply_lane` owns the single-writer rule.
    """
    fetched = _fetch_lane(engine, settings, lane, fetcher)
    # The single-lane seam drops the seed-refusal note: `_apply_lanes` is the operator-visible path
    # that surfaces it. This function stays `-> LaneReport` for its one-lane callers and the tests.
    report, _seed_refusal = _apply_lane(engine, lane, fetched, run_id)
    return report


@dataclass(frozen=True)
class _FetchedLane:
    """One lane's network half, carried from the fetch phase to the serial apply phase.

    A frozen carrier rather than a tuple because `_fetch_lanes` holds one per lane across a thread
    boundary and the apply half reads all three fields; a positional tuple there is the shape
    that silently transposes `budget` and `result` on the next edit.
    """

    result: LaneResult
    budget: CompanyBudget
    fetch_seconds: float


def _lane_company_cap(settings: Settings, lane_name: str) -> int | None:
    """This lane's cap on new companies: its override if one is named, else the shared default.

    `"unlimited"` becomes `None`, which is `CompanyBudget`'s own uncapped sentinel — translated
    here rather than in `Settings` so `CompanyBudget` stays the one place that decides what
    "no cap" means.
    """
    override = settings.lane_new_companies_per_run_overrides.get(lane_name)
    if override is None:
        return settings.lane_new_companies_per_run
    return None if override == "unlimited" else override


# The override-table key that bounds a lane's TIER-1 admissions separately: `"<lane>.tier1"`.
# The table's declared type is `dict[str, int | "unlimited"]`, so it carries this key and its
# non-negative validator applies to it unchanged — which is why no new `Settings` field was
# added. D-459 recorded the table as "keyed by LANE, not tier" and deferred the work for that
# reason; a suffixed key is the smallest thing that makes the tier addressable without a second
# knob to keep in sync with the first, and it keeps the two bounds of one lane side by side in
# `config.toml` where an operator reads them together.
_TIER1_KEY_SUFFIX = ".tier1"


def _lane_tier1_budget(settings: Settings, lane_name: str) -> CompanyBudget | None:
    """A SEPARATE budget for this lane's tier-1 admissions, or None when none is configured.

    None — the shipped state, since no `"<lane>.tier1"` key ships — means tier 1 goes on charging
    the lane's own cap exactly as it did before the tier existed, so an upgrade moves no tenant's
    admissions. A key present means the tier is bounded independently: refuse tier 2 freely, admit
    tier 1 under its own bound (D-452's recommended shape, D-459's deferred item).

    `"unlimited"` becomes `CompanyBudget(None)` by the same translation `_lane_company_cap` makes
    and for the same reason — an uncapped tier is still a budget that reports what it admitted.
    """
    override = settings.lane_new_companies_per_run_overrides.get(
        f"{lane_name}{_TIER1_KEY_SUFFIX}"
    )
    if override is None:
        return None
    return CompanyBudget(None if override == "unlimited" else override)


def _fetch_lane(
    engine: Engine, settings: Settings, lane: Lane, fetcher: Fetcher
) -> _FetchedLane:
    """A lane's PACED NETWORK half — everything before the first write. Runs off the main thread.

    Split from the apply half so `_fetch_lanes` can overlap lanes on DIFFERENT hosts while
    `apply_board`, the pipeline's single writer, stays serial. Safe to run concurrently for two
    reasons that are properties of code this function does not own, so both are stated here:

    * `Fetcher` is thread-safe BY DESIGN and already used this way by the scan. It keeps a
      `threading.Lock` per host, held for a request's FULL duration, and paces INSIDE that lock.
      So two lanes on one host serialize and the 1 req/s contract holds unchanged — running
      lanes concurrently is NOT a load increase on any third party, which is what keeps this out
      of the owner-gated pacing question.
    * `budget` is per LANE, constructed here, so no two threads share one. The cap was always
      per lane; this changes nothing about it.

    The admission closure is the substantive half of the cap and it lives HERE, with the runner,
    because it needs the store. `CompanyBudget.admit()` has no notion of *new* and deliberately
    does not build one (`lanes/admission.py` says so in its own docstring): without the
    is-it-known check every one of the ten slots goes to a company already stored, reach never
    widens, and the refusal list looks exactly like a normal capped run — a control failure that
    nothing reports. An already-known company is therefore admitted FREE and is not charged.

    Each `admits` call opens and closes its OWN short connection. Holding one open across
    `collect()` would pin a SQLite reader — and its read snapshot — for the whole of the lane's
    paced network work, blocking WAL checkpointing and standing in the path of a migration for
    minutes. The protocol calls `admits` once per distinct `(provider, slug)`, so this is a few
    dozen calls a run, which is nothing beside a one-second-per-host fetch pace. Under
    concurrency those are SQLite READERS, which WAL permits alongside each other and alongside
    the single writer.
    """
    budget = CompanyBudget(
        _lane_company_cap(settings, lane.name), tier1=_lane_tier1_budget(settings, lane.name)
    )

    def admits(provider: str, slug: str, *, tier1: bool = False) -> bool:
        with engine.connect() as conn:
            if company_exists(conn, provider=provider, slug=slug):
                return True
        return budget.admit(provider, slug, tier1=tier1)

    # `perf_counter` for the same reason `_StageClock` uses it: these are durations, and a
    # wall-clock subtraction is wrong across an NTP step.
    started = perf_counter()
    result = lane.collect(fetcher, admits)
    return _FetchedLane(result=result, budget=budget, fetch_seconds=perf_counter() - started)


class _LaneApplyFailed(Exception):
    """`apply_board` raised for one of a lane's companies.

    The PRIMARY cause a run reports even when the seed drain beside it also failed (D-418): the
    apply is what cost the run its postings, and it must be named every failed-apply run. Carries
    the original exception in `cause` so the runner reports the real fault rather than this
    wrapper; when persistence also broke, that failure rides along as this exception's `__cause__`.
    """

    def __init__(self, cause: BaseException, *, seed_refusal: str | None = None) -> None:
        super().__init__(repr(cause))
        self.cause = cause
        # The unroutable-seed refusal note `_persist_seed_work` RETURNED even though the apply
        # failed. Carried here because the failed apply raises before `_apply_lane` can return it,
        # and `_apply_lanes` appends a returned note only on a clean apply -- so without this a
        # drain goes quiet about its refusals exactly on the runs already in trouble. None when
        # the seed persistence itself also failed (it returns nothing) or when there was no refusal.
        self.seed_refusal = seed_refusal


class _LaneSeedPersistFailed(Exception):
    """The seed drain raised while `apply_board` SUCCEEDED — a distinct phase from a broken apply.

    Separated so the runner does not label a clean apply with a broken drain `apply failed`, which
    would send an operator to the wrong phase. When the apply ALSO failed this is NOT raised —
    `_LaneApplyFailed` is, because the apply is the primary cause.
    """

    def __init__(self, cause: BaseException) -> None:
        super().__init__(repr(cause))
        self.cause = cause


def _apply_lane(
    engine: Engine, lane: Lane, fetched: _FetchedLane, run_id: int
) -> tuple[LaneReport, str | None]:
    """Land one lane's collected companies. **Runs on the main thread, always.**

    `apply_board` is the pipeline's single writer and this function is where it is called, so
    keeping this out of the worker pool is the whole reason the fetch/apply split exists. Two
    lanes applying concurrently would put two writers on one SQLite store.

    Returns the lane's report AND the seed-refusal note from `_persist_seed_work` (or `None`), so
    `_apply_lanes` can put the refusal in its RETURNED errors. The note is RETURNED on a clean apply
    and carried on `_LaneApplyFailed` when the apply raises below, so the refusal survives and is
    surfaced either way.
    """
    result = fetched.result
    budget = fetched.budget
    apply_started = perf_counter()
    # Whether every snapshot landed. A lane's seed attempts are persisted in EITHER case (see
    # below), and this is what decides with which `resolved` value.
    applied_cleanly = False
    apply_error: Exception | None = None
    applied: list[tuple[str, str]] = []
    try:
        applied = _apply_snapshots(engine, result, run_id, lane.name)
        applied_cleanly = True
    except Exception as exc:  # noqa: BLE001 - captured to re-raise as the primary cause below
        apply_error = exc
    # The seed write runs in EITHER case -- a drain that stops the moment an apply fails is not a
    # drain. It is NOT a `finally`, because a `finally` that itself raises REPLACES the apply
    # exception: the runner would then report the persistence failure's repr, mislabelled, and the
    # broken apply would be invisible. So the apply exception is captured and stays the primary
    # cause, with any persistence failure attached to it rather than substituted for it.
    try:
        seed_refusal = _persist_seed_work(
            engine, lane, result, run_id, applied_cleanly=applied_cleanly
        )
    except Exception as persist_exc:  # noqa: BLE001 - must not mask an apply failure
        if apply_error is None:
            # Apply SUCCEEDED; only the seed drain broke. A distinct phase from a broken apply,
            # and labelling it `apply failed` would send an operator to the wrong one.
            raise _LaneSeedPersistFailed(persist_exc) from persist_exc
        # BOTH broke. The apply is the PRIMARY cause (D-418): it is what cost the run its postings
        # and must be reported every failed-apply run; the persistence failure rides along as this
        # exception's `__cause__` rather than replacing it. No refusal note to carry: persistence
        # raised, so it returned nothing.
        raise _LaneApplyFailed(apply_error) from persist_exc
    # Apply failed but the seed drain SUCCEEDED, so it may have RETURNED a refusal note. Carry it on
    # the exception -- `_apply_lanes` cannot reach the normal-return path that would otherwise
    # append it, and a refused seed is still a real lane defect on a failed-apply run.
    if apply_error is not None:
        raise _LaneApplyFailed(apply_error, seed_refusal=seed_refusal) from apply_error

    tally = result.tally
    # The reach the run actually ADDED, which `budget.admitted` is not: the cap approves a
    # company BEFORE its bodies are fetched, so one whose every body request failed emits no
    # snapshot, is never handed to `upsert_lane_company` above, and gets no company row. Both
    # halves are in scope right here -- the budget knows which pairs it judged new, and
    # `result.snapshots` is exactly what `_apply_snapshots` just landed -- so this is an
    # intersection rather than a store round-trip, and it is honest because it is reached only
    # after `_apply_snapshots` returned cleanly (a partial apply raises above). Intersecting
    # rather than counting snapshots is what keeps an already-stored company, which also lands a
    # snapshot, out of a number that means new reach. The lane's own spelling on both sides: the
    # protocol requires `admits` and the snapshot to carry the same `(provider, slug)`. `landed`
    # is what `_apply_snapshots` actually upserted, not `result.snapshots`: a company whose every
    # posting was filed onto another company's row by its job id (`_route_by_stored_posting`)
    # got no row of its own and added no reach.
    # Case-folded: the budget admits one spelling of a slug, and a snapshot may carry another.
    landed = {(provider, slug.casefold()) for provider, slug in applied}
    return (
        LaneReport(
            name=lane.name,
            counts=tally.counts,
            attempted=tally.attempted,
            resolved=tally.resolved,
            is_silent_outage=tally.is_silent_outage,
            admitted=budget.admitted,
            refused=budget.refused,
            persisted_new=tuple(
                key for key in budget.admitted if (key[0], key[1].casefold()) in landed
            ),
            # One per `apply_board` call, i.e. per `scan_kind='lane'` row written -- counted after
            # routing, which can split one collected snapshot across several company rows.
            snapshots=len(applied),
            search_pages=result.search_pages,
            search_outcomes=result.search_outcomes,
            second_try=result.second_try,
            not_attemptable=result.not_attemptable,
            not_attempted=tuple(str(note) for note in result.not_attempted),
            skipped=tally.skipped,
            fetch_seconds=fetched.fetch_seconds,
            apply_seconds=perf_counter() - apply_started,
        ),
        seed_refusal,
    )


# Providers whose posting id names ONE job across the whole provider, not merely within a company:
# a LinkedIn job id is the job wherever it is listed. The store's key is `(company_id,
# provider_posting_id)`, so for these alone a posting is found by its id before its company.
_PROVIDER_WIDE_POSTING_IDS = frozenset({LINKEDIN_PROVIDER})


def _route_by_stored_posting(
    conn: SAConnection, company: LaneCompanySnapshot
) -> list[LaneCompanySnapshot]:
    """`company` split so that each posting the store already holds lands on the row holding it.

    Two sources can see one LinkedIn job under two company slugs: the LinkedIn lane reads the
    true slug off the card, and the job-apps lane, which never sees one, files a first sighting
    under a namespaced guess (`jobapps.linkedin_identity`). Keyed by company, the second observer
    would INSERT a second posting for the same job. Filed by the job id instead, it UPDATES the
    first -- whichever lane got there first, in this run or an earlier one, since each company
    is looked up at its own apply, after every company before it has committed.

    **An observation that did not look is not the record of truth for a row that exists.** A
    posting whose id is stored and which declares `"liveness"` -- a directory read, not a fetch
    -- is made to declare every column too (`CONVERGED_SECONDHAND`), so it writes nothing over
    the row: not over the LinkedIn lane's live reading, and not over its own first reading from
    an earlier run, which would otherwise be revised back and forth against the LinkedIn lane's
    rendering of the same page. Decided here rather than in the lane because only here is it
    known: two lanes can store one job in one run, and the lane's view is from before either.
    A live listing declares nothing and still refreshes the row, which is what it is for.

    Every other provider passes through untouched: an ATS posting id is unique within one board
    only, so an id match across two companies there says nothing.
    """
    if company.provider not in _PROVIDER_WIDE_POSTING_IDS:
        return [company]
    stored = posting_slugs(
        conn,
        provider=company.provider,
        posting_ids=[raw.provider_posting_id for raw in company.snapshot.postings],
    )
    groups: dict[str, list[RawPosting]] = {}
    for raw in company.snapshot.postings:
        slug = stored.get(raw.provider_posting_id)
        if slug is not None and "liveness" in raw.secondhand:
            raw = raw.model_copy(update={"secondhand": raw.secondhand | CONVERGED_SECONDHAND})
        groups.setdefault(company.slug if slug is None else slug, []).append(raw)
    return [
        replace(company, slug=slug, snapshot=lane_snapshot(raws, company.snapshot.url))
        for slug, raws in groups.items()
    ]


def _routed_snapshots(
    engine: Engine, snapshots: Sequence[LaneCompanySnapshot]
) -> Iterator[LaneCompanySnapshot]:
    """`snapshots`, each routed by `_route_by_stored_posting` at the moment it is reached.

    Lazy, so each company is looked up at its own apply, after every company before it has
    committed -- the store it is routed against is the store it is written to.
    """
    for company in snapshots:
        with engine.connect() as conn:
            routed = _route_by_stored_posting(conn, company)
        yield from routed


def _apply_snapshots(
    engine: Engine, result: LaneResult, run_id: int, lane: str
) -> list[tuple[str, str]]:
    """Land every company a lane collected, returning the `(provider, slug)` of each apply.

    ONE entry per `apply_board` call, and so per `scan_kind='lane'` `board_scans` row it wrote:
    after routing, one collected snapshot may land as several (`_route_by_stored_posting`), and
    the funnel's `lanes:board_scans` cross-check compares this count against those rows.

    Raises on the first company that cannot be applied.
    """
    applied: list[tuple[str, str]] = []
    for company in _routed_snapshots(engine, result.snapshots):
        # `upsert_lane_company` is called for EVERY snapshot, including a company the store
        # already holds — the convergence case a lane exists to produce. It is conflict-safe by
        # design and leaves an existing row's `source` and `watched` alone, so this can never
        # relabel a registry company or unwatch a board the user watches; running it
        # unconditionally is what guarantees a `company_id` to apply against without a branch.
        #
        # `watched=False` is what the upsert writes for a NEW row, and it is load-bearing:
        # `scan/coordinator` looks a watched company's provider up in the six-provider map and
        # appends `unknown provider` to `summary.errors` on a miss. A watched company keyed to a
        # lane's own provider name would add that line to every run forever, and ten new
        # companies a run makes the run error count meaningless inside a week.
        #
        # One short transaction per company, not one around the loop: `apply_board` opens and
        # commits its own per-board transaction, which is the per-board atomicity guarantee an
        # outer transaction would silently take away.
        with engine.begin() as conn:
            # The id comes back from the upsert rather than from a second select on
            # `(provider, slug)`: the row the upsert resolved to may be stored under a
            # different SLUG CASE than the lane offered, and re-selecting by the lane's
            # spelling would then find nothing (`queries.stored_slug`).
            company_id = upsert_lane_company(
                conn,
                provider=company.provider,
                slug=company.slug,
                # The employer's display name, which the funnel's leads table and the morning
                # artifact render. It only reaches `companies.name` on INSERT: the upsert leaves
                # an existing row's name alone, so a lane can never overwrite a curated registry
                # name — which matters because `scan/apply.py` feeds `companies.name` into the
                # `cross_host` posting identity, so rewriting it would silently re-key that
                # company's identities.
                name=company.name,
                # A tier-1 secondhand convergence (Indeed) asks for the board to be watched so the
                # next scan drains its stale JD (D-414(a)); every other lane leaves this False and
                # `upsert_lane_company` behaves exactly as before. The flag only ever turns watching
                # on, so passing it unconditionally cannot unwatch anything.
                watch=company.watch,
            )
        # `scan_kind="lane"`, and the default is not good enough here: `apply_board` writes a
        # `board_scans` row every time, and board coverage outer-joins that table on
        # `(company_id, run_id)`. A lane touching an already-watched company would otherwise
        # emit a SECOND row for that pair, so the company appears twice — once measured, once
        # enumerated-only — inflating `corpus_boards` and every bucket count. `lane` names the
        # lane on the row, so `count_lane_captures` credits a capture only to the lane that landed
        # it (T199).
        apply_board(engine, company.snapshot, company_id, run_id, scan_kind="lane", lane=lane)
        applied.append((company.provider, company.slug))
    return applied


def _persist_seed_work(
    engine: Engine,
    lane: Lane,
    result: LaneResult,
    run_id: int,
    *,
    applied_cleanly: bool,
) -> str | None:
    """The seed half of the single-writer rule. Runs on the main thread after the apply attempt.

    **Returns a one-line refusal note** when any discovered seed URL was not safely seedable, else
    `None`. It is RETURNED, not written to `runs.errors_json` here, so the caller can thread it to
    `_apply_lanes`' returned errors -- the path an operator actually reads (see the block comment at
    the return, and `_resolver_error_note` for the same pattern).

    **IT RUNS EVEN WHEN THE APPLY FAILED, AND THAT IS THE WHOLE POINT.** Before this, the
    attempts were charged after the last `apply_board`, so one company that could not be applied
    skipped the seed write entirely: the runner reported the lane error, every seed stayed at the
    same attempt count, and each was re-fetched at one GET **every run forever**. A drain that
    stops draining the moment anything goes wrong is not a drain.

    **A SEED'S FETCH-COST AND ITS APPLY-OUTCOME ARE CHARGED SEPARATELY,** because a seed can
    resolve and still fail to land when the batch apply aborts on a DIFFERENT company. Three cases,
    from `(seed_id, resolved)` and the batch's `applied_cleanly`:

    * resolved AND applied_cleanly -> mark resolved, charge as today.
    * resolved AND NOT applied_cleanly -> re-queue: `resolved=False`, `charge=False`. The seed's
      own FETCH succeeded, so the fetch ceiling must not retire it; `resolved_at` stays NULL so a
      clean run can land the posting. Charging it here is the bug this splits out: at
      `attempts == max_attempts - 1` the increment retires it and `unresolved_seeds` never selects
      it again -- a real posting lost forever, which the old "costs one redundant GET next run"
      note was blind to because at the ceiling there is no next run for it.
    * NOT resolved -> charge as today (`resolved=False`, charged). The fetch failed; the ceiling
      is what retires it.

    A seed in `result.uncharged_resolved` (a redundant alias closed without a GET) is marked
    resolved WITHOUT a charge on a clean apply, and re-queued uncharged on a failed one -- it never
    spent a request, so the ceiling has nothing to count against it.

    **D-418 -- the replacement for the old blanket charge is NAMED, not a silent leak.** Not
    charging a resolved-but-unapplied seed means a DETERMINISTIC per-company apply failure would
    re-fetch that company's seeds every run. That is acceptable ONLY because it is LOUD: the apply
    exception propagates from `_apply_lane` (which re-raises it as the primary cause) to
    `_apply_lanes`, which reports it every such run. This is a VISIBLE retry chosen over silently
    aging a real posting out of the queue. If that report ever stops firing, this trade is a leak.

    The attempts are charged BEFORE the discoveries are recorded, and the order is deliberate:
    a resolver that succeeded on a seed whose URL its own run also re-discovered must close the
    existing row rather than have the re-discovery read as an untouched new one. Recording
    first cannot actually reopen it — `record_seeds` touches nothing on conflict — but the
    order states the intent where the next reader of this loop will see it.
    """
    if not (result.seed_attempts or result.discovered_seeds):
        return None
    now = utcnow()
    uncharged = set(result.uncharged_resolved)
    with engine.begin() as conn:
        for seed_id, resolved in result.seed_attempts:
            if resolved and not applied_cleanly:
                # Fetch succeeded, but the batch apply did not prove every snapshot landed --
                # applies are PER-COMPANY transactions, so an earlier company may already have
                # committed while a later one aborted; this seed's own posting is simply unproven,
                # not necessarily rolled back. Re-queue UNCHARGED and unclosed so a clean run can
                # still land it, rather than retire a real posting at the fetch ceiling.
                record_seed_attempt(
                    conn, seed_id, run_id=run_id, now=now, resolved=False, charge=False
                )
            else:
                # A clean apply closes a resolved seed; an unresolved one is charged so its fetch
                # ceiling retires it. A redundant alias resolved without a GET, so it closes free.
                record_seed_attempt(
                    conn,
                    seed_id,
                    run_id=run_id,
                    now=now,
                    resolved=resolved and applied_cleanly,
                    charge=seed_id not in uncharged,
                )
        written = record_seeds(
            conn,
            result.discovered_seeds,
            discovered_by=lane.name,
            run_id=run_id,
            now=now,
        )
    # RETURNED, not written to `runs.errors_json` here — mirroring the resolver-crash path
    # (`_resolver_error_note`), whose direct `append_run_error` was removed because no operator
    # surface queries that column, so a refusal was durable and INVISIBLE at once. `_apply_lane`
    # threads this up to `_apply_lanes`, which appends it to its RETURNED errors — reaching
    # `summary.errors` (the morning digest, the console) and `runs.errors_json` (via `finish_run`),
    # recorded exactly once. A lane emitting URLs nothing can route is a real defect in that lane;
    # swallowing it would make the lane look like one that simply found nothing — the
    # absent-versus-zero confusion the acquisition tally exists to prevent. It is NOT fatal: the
    # seeds beside it were written.
    if written.unroutable:
        return (
            f"lane {lane.name}: {len(written.unroutable)} seed url(s) were not safely "
            f"seedable (bad scheme/host/port or control chars) and were skipped, first: "
            f"{written.unroutable[0]!r}"
        )
    # `result.resolver_errors` is NOT persisted here either. It was, straight to `runs.errors_json`
    # via `append_run_error` — but nothing an operator reads queries that column. `_apply_lanes`
    # surfaces it through `_resolver_error_note` into its RETURNED errors instead. Writing it here
    # as well would double-record it.
    return None


def _resolver_error_note(lane_name: str, result: LaneResult) -> str | None:
    """The one visible line for a run in which a resolver crashed on a seed, or `None`.

    Built from the returned `LaneResult` so `_apply_lanes` can put it in its RETURNED errors — the
    list that becomes `summary.errors` (the morning digest, the console) and `stage_errors`
    (`runs.errors_json`, via `finish_run`). `_persist_seed_work` used to write this straight to
    `errors_json`, where no operator surface ever read it; that direct write is gone, so the crash
    is recorded once, on the path a reader actually sees. Each `resolver_errors` entry is a
    formatted `url: repr(exc)` string, not a typed record — one summary line names the count and
    the first, matching how `written.unroutable` is reported.
    """
    if not result.resolver_errors:
        return None
    return (
        f"lane {lane_name}: {len(result.resolver_errors)} seed(s) crashed the resolver, "
        f"first: {result.resolver_errors[0]}"
    )


def _refused_seed_note(lane_name: str, result: LaneResult) -> str | None:
    """The one visible line for a run whose PRODUCER dropped a malformed seed URL, or `None`.

    Distinct from `_persist_seed_work`'s `unroutable` note, which catches a malformed URL that
    reached the single WRITE point: a producer (`indeed.tenant_seed_url`, `jsonld._discover`) drops
    a malformed candidate BEFORE it ever becomes a `discovered_seeds` entry, so without this the
    defect is invisible past the write path -- the absent-versus-zero confusion the acquisition
    tally exists to prevent. The ordinary "resolves to a known board / names no vendor" case is NOT
    carried in `refused_seeds`, so this never turns a quiet no-vendor day into noise. Built from the
    returned `LaneResult` so `_apply_lanes` can put it in its RETURNED errors -- the list that
    becomes `summary.errors` and `runs.errors_json` (via `finish_run`) -- matching how a resolver
    crash and a write-point refusal are each reported: one summary line names the count and the
    first.
    """
    if not result.refused_seeds:
        return None
    return (
        f"lane {lane_name}: {len(result.refused_seeds)} discovered seed url(s) were malformed "
        f"(bad scheme/host/port or control chars) and were dropped, first: "
        f"{result.refused_seeds[0]!r}"
    )


def _degraded_search_note(lane_name: str, result: LaneResult) -> str | None:
    """The one visible line for a lane whose EVERY search failed after its first page, or `None`.

    The host degrading under paging rather than running out of results. Built from the returned
    `LaneResult`, like the two notes above, so it reaches `summary.errors` and `runs.errors_json`.
    """
    if not result.degraded_under_paging:
        return None
    return (
        f"lane {lane_name}: search degraded: every one of {len(result.search_outcomes)} "
        "search(es) failed after its first page, so the host is degrading under paging rather "
        "than running out of results; kept their first pages"
    )


def _retract_projected(outcomes: Counter[ProjectionLeadOutcome]) -> None:
    """Un-count one `PROJECTED` lead, for a lead whose projection is repudiated after the fact.

    One caller: the `ResumeLineageMismatch` arm. The sidecars landed, so the lead was counted, and
    then `run_tailor` proved the document it was handed is not the one that lineage describes —
    before parsing or rendering anything. So the lead never advanced out of projection, and the
    count has to say so: a reader's only balance is `served == projected + drops`, and a lead
    counted in both terms makes that arithmetic unclosable.

    Deletes the key at zero rather than leaving `PROJECTED: 0` behind. `projection_outcomes` is
    empty by default precisely so an outcome that never occurred is ABSENT rather than zero — a
    residual zero would claim projection ran and advanced nothing, which is a different report.
    """
    outcomes[ProjectionLeadOutcome.PROJECTED] -= 1
    if outcomes[ProjectionLeadOutcome.PROJECTED] == 0:
        del outcomes[ProjectionLeadOutcome.PROJECTED]


def _refresh_order(rows: list[QueueRow]) -> list[QueueRow]:
    """T113: the standing queue in the order a stranded gate reading costs most.

    First the leads a judge `eligible` would move INTO the apply lane — 0-B's two requirement
    holds, which a re-key demotes (D-547: 237), and a hold on a judge `ineligible` the fresh
    reading may not repeat. Asked of `lane_decision` itself, with the verdict substituted, rather
    than by naming the reasons: the release is `review_gate.classify`'s decision and a list
    restated here would drift from it. Then the apply lane, then the rest.
    Newest first within each. A closed lead lands in `_closed` whatever the judge says, so it is
    never sent.
    """

    def rank(row: QueueRow) -> tuple[int, int]:
        if lane_decision(row).lane == "":
            return (1, -row.posting_id)
        if lane_decision(replace(row, judge_verdict="eligible")).lane == "":
            return (0, -row.posting_id)
        return (2, -row.posting_id)

    return sorted((row for row in rows if row.status != "closed"), key=rank)


def _record_on_disk_links(
    engine: Engine,
    settings: Settings,
    posting_ids: Sequence[int],
    *,
    prober: LivenessProber | None,
    fetcher: Fetcher | None,
    skip_scan: bool,
    console: Console,
) -> tuple[list[str], Mapping[int, str]]:
    """Record employer links the ledgers and stored short links already name (D-690).

    Runs after the slate is chosen and before any route is computed, so this run's delivery uses
    the link. A failure costs the link and nothing else: the lead is delivered with the aggregator
    wrapper exactly as every run before this step did, and the error line says so.
    """
    # `--no-scan` is the documented offline switch, so the short-link half must not reach the
    # network when it is on; the ledger half is already gated on the caller's prober.
    if skip_scan:
        fetcher = None
    try:
        routes = load_apply_routes(settings.config_dir)
        with engine.connect() as conn:
            # The standing queue as well as this slate: a browser check recorded weeks ago is
            # evidence for a lead already delivered, not only for one ranked today.
            _, standing = requisition_holder_urls(conn)
        report = record_on_disk_links(
            engine,
            [*posting_ids, *standing],
            routes=routes,
            prober=prober,
            fetcher=fetcher,
            now=utcnow(),
        )
    except Exception as exc:  # a link is an improvement to a lead, never a condition of the run
        return (
            [f"on-disk links: no employer link recorded this run ({type(exc).__name__}: {exc})"],
            {},
        )
    if report.ledger_considered or report.grnh_considered:
        skipped = []
        if report.ledger_unmeasured:
            skipped.append("ledger half unmeasured: no liveness prober")
        if report.grnh_unmeasured:
            skipped.append("short-link half unmeasured: no fetcher")
        console.print(
            f"on-disk links: {report.ledger_written} ledger link(s) and "
            f"{report.grnh_written} short link(s) recorded "
            f"({report.ledger_considered} ledger candidate(s), {report.grnh_considered} short "
            f"link(s); {report.ledger_dead + report.grnh_dead} dead, "
            f"{report.ledger_unknown + report.grnh_unknown} unknown"
            + (f"; {'; '.join(skipped)}" if skipped else "")
            + ")"
        )
    return [], report.links


def _drain_grnh_backlog(
    engine: Engine,
    settings: Settings,
    *,
    run_id: int,
    fetcher: Fetcher | None,
    console: Console,
) -> list[str]:
    """Follow this run's share of the stored `grnh.se` seeds and propose the boards (D-690).

    `fetcher=None` leaves the backlog unmeasured, never empty. Never fatal for the same reason the
    death sweep is not: the corpus without this step is the corpus every earlier run ranked.
    """
    if fetcher is None:
        return []
    try:
        report = drain_grnh_seeds(
            engine,
            fetcher=fetcher,
            run_id=run_id,
            now=utcnow(),
            data_dir=settings.data_dir,
        )
    except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
        return [f"grnh seeds: backlog drain failed ({type(exc).__name__}: {exc})"]
    if report.problem is not None:
        return [f"grnh seeds: backlog drain wrote nothing ({report.problem})"]
    if report.followed:
        names = f" ({report.proposed} new in {report.candidates_path.name})" if (
            report.candidates_path is not None
        ) else ""
        console.print(
            f"grnh seeds: followed {report.followed} of {report.selectable} selectable, "
            f"{report.resolved} board(s) resolved, {report.already_known} already known, "
            f"{report.removed} removed by you, {report.failed} failed{names}"
        )
    return []


def _link_local_twins(
    engine: Engine, shortlist_ids: Sequence[int], console: Console
) -> tuple[list[str], Mapping[int, str]]:
    """Record employer links for this slate's and the standing queue's lane leads (D-689).

    Never fatal: a run that cannot write a link delivers the lead with the lane's own link, as
    every run before this step did, and says so.
    """
    try:
        with engine.begin() as conn:
            _, standing = requisition_holder_urls(conn)
            report = record_local_twins(
                conn,
                [*shortlist_ids, *standing],
                now=utcnow(),
                exclude_job_ids=frozenset(applied_job_ids(conn)),
            )
    except Exception as exc:  # a link is an improvement to a lead, never a condition of the run
        return (
            [f"local twins: no employer link recorded this run ({type(exc).__name__}: {exc})"],
            {},
        )
    console.print(
        f"local twins: {report.written} employer link(s) recorded "
        f"({report.considered} lane lead(s) checked, {report.company_matched} with a watched board)"
    )
    return [], report.links


def _record_probed_links(
    engine: Engine, results: Mapping[int, Liveness], console: Console
) -> tuple[list[str], Mapping[int, str]]:
    """Record the working page of each live lead whose stored page does not open the job.

    It replaces a recorded link only when that link is the same job's page that does not open (a
    local twin or a ledger can have written it), never another page somebody verified. Never fatal,
    as the other link steps are not."""
    found = {pid: r.apply_url for pid, r in results.items() if r.apply_url is not None}
    if not found:
        return [], {}
    links: dict[int, str] = {}
    try:
        with engine.begin() as conn:
            recorded = read_application_destinations(conn, sorted(found))
            for posting_id, url in found.items():
                held = recorded.get(posting_id)
                if held is not None and (
                    held.url == url or (embedded_job_url(held.url) or ("",))[0] != url
                ):
                    continue
                record_application_destination(
                    conn, posting_id=posting_id, url=url, source_url=url,
                    evidence_ref="liveness", verified_at=utcnow(),
                )
                links[posting_id] = url
    except Exception as exc:  # noqa: BLE001 - a link is never a condition of the run
        return [f"liveness: no working link recorded this run ({type(exc).__name__}: {exc})"], {}
    console.print(f"liveness: {len(links)} working link(s) recorded for jobs with no hosted page")
    return [], links


def _reject_by_live_text(
    engine: Engine, settings: Settings, ads: Mapping[int, str], console: Console
) -> tuple[list[str], set[int]]:
    """T453's step for one set of probed pages. A fault costs the step and nothing else."""
    try:
        rejected, errors = reject_by_live_text(engine, settings, ads)
    except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
        return [f"live text: not read this run ({type(exc).__name__}: {exc})"], set()
    console.print(f"live text: {len(ads)} page(s) read, {len(rejected)} rejected by the rules")
    return errors, rejected


def _closed_twin_priority(engine: Engine, console: Console) -> frozenset[int]:
    """The standing wrappers whose only employer twin is closed (D-691).

    Read-only and over the standing queue, because that is the population the death probe's class
    covers and the one whose death the owner feels. A failure returns the empty set: without a
    priority the sweep behaves exactly as before, so no run is lost to this read.
    """
    try:
        with engine.connect() as conn:
            _, standing = requisition_holder_urls(conn)
            queued = find_closed_twin_wrappers(
                conn, sorted(standing), exclude_job_ids=frozenset(applied_job_ids(conn))
            )
    except Exception as exc:  # noqa: BLE001 - a priority list is never a condition of the run
        console.print(
            f"closed twins: no priority this run ({type(exc).__name__}: {exc})", soft_wrap=True
        )
        return frozenset()
    if queued:
        console.print(
            f"closed twins: {len(queued)} wrapper(s) whose only employer twin is closed queued "
            "for the death probe"
        )
    return frozenset(queued)


def _execution_inputs(
    engine: Engine, settings: Settings, posting: RankedPosting
) -> tuple[object, ...] | None:
    """Read admission facts again at execution; None means already withdrawn.

    No ranking/preflight, evaluation or disposition writes. Changed duplicate evidence defers
    to the next normal rank, preserving its survivor and completeness policies.
    """
    pid = posting.posting_id
    with engine.connect() as conn:
        row = conn.execute(select(
            postings.c.job_id, postings.c.status, postings.c.title, postings.c.locations_json,
            postings.c.remote_policy, postings.c.content_hash, posting_body().label("body_text"),
            postings.c.url, effective_apply_url().label("apply_url"),
            verified_application_url().label("verified_url"),
            companies.c.provider, companies.c.name, jobapps_employer_url().label("employer_url"),
        ).join(companies, companies.c.id == postings.c.company_id)
          .where(postings.c.id == pid)).first()
        versions = current_posting_versions(conn, [pid])
        version = versions.get(pid)
        if (row is None or version is None or row.status == "closed"
                or row.title != posting.title or row.name != posting.company):
            return None
        job = int(row.job_id)
        if row.provider not in PROVIDER_NAMES and is_held_lane_copy(conn, pid):
            return None
        if (job in owner_holds(conn) or job in skipped_job_ids(conn)
                or job in reported_job_ids(conn)
                or job in applied_job_ids(conn)
                or job in live_dispositions(conn, now=utcnow(), job_ids=[job])):
            return None
        identity = current_identity(conn, settings)
        profile_hash, rules_hash = identity if identity is not None else (None, None)
        vids = [version.posting_version_id]
        verdict = current_verdicts(conn, vids, profile_hash, rules_hash).get(pid)
        facts, band = current_judge_inputs(conn, settings)
        gates = current_gate_verdicts(
            conn, vids, facts, load_rules(settings.config_dir), model=settings.gate.model,
            effort=gate_effort_key(settings.gate.effort), target_band=band,
        )
        if verdict == "ineligible" or gates.get(pid) == "ineligible":
            return None
        # Use the routine ranker's authoritative destination semantics on both sides. A lead that
        # names no requisition shares none, so the holders are not read for it (T573).
        key = posting_requisition_key(row.url, row.employer_url, row.verified_url)
        if key is not None:
            holders, delivered = requisition_holder_urls(conn)
            conflict = pid not in delivered and any(
                other != pid and posting_requisition_key(*urls) == key
                for other, urls in holders.items()
            )
            if conflict and job not in manual_job_ids(conn):
                return None
        identities = load_identities(conn, [pid]).get(pid, ())
        peers = tuple(
            (i.kind, i.identity_key, tuple(tuple(r) for r in conn.execute(select(
                tables.posting_identities.c.posting_id, postings.c.status,
                postings.c.job_id, postings.c.content_hash,
                func.max(tables.eligibility_evaluations.c.id),
            ).join(postings, postings.c.id == tables.posting_identities.c.posting_id)
             .outerjoin(tables.posting_versions,
                        tables.posting_versions.c.posting_id == postings.c.id)
             .outerjoin(tables.eligibility_inputs,
                        tables.eligibility_inputs.c.posting_version_id
                        == tables.posting_versions.c.id)
             .outerjoin(tables.eligibility_evaluations,
                        tables.eligibility_evaluations.c.input_id == tables.eligibility_inputs.c.id)
             .where(tables.posting_identities.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
                    tables.posting_identities.c.kind == i.kind,
                    tables.posting_identities.c.identity_key == i.identity_key)
             .group_by(postings.c.id)
             .order_by(postings.c.id)).all()))
            for i in identities if i.kind in {spec.name for spec in SUPPRESSING_KINDS}
        )
        return (
            tuple(row), version, run_policy_version(conn, settings), verdict, gates.get(pid),
            current_requirement_flags(conn, vids, profile_hash, rules_hash).get(pid),
            current_gate_seniority(conn, vids, facts, model=settings.gate.model,
                                   target_band=band).get(pid),
            form_question_hits(conn, versions).get(pid), job in manual_job_ids(conn), peers,
        )


def _lead_lanes(
    engine: Engine, settings: Settings, leads: Sequence[RankedPosting]
) -> tuple[dict[int, tuple[str, int | None]], int, TenantAssumptionTally | None]:
    """(posting_id -> (`review_gate.lane`'s verdict, its current `posting_version_id`), count of
    leads with NO readable gate reading, the review gate's tenant-assumption tally), computed
    BEFORE the tailor loop (T43) so the expensive render is spent on apply-lane leads only.

    The ONE lane definition `delivery/queue.py` already calls at sync time, fed the same shape of
    facts `delivery_queries.review_job_ids` reads for the standing queue — so a lead tailored (or
    not) here can never disagree with the lane `sync_queue` files its folder under later, because
    both call sites are `review_gate.lane` reading the CURRENT evaluation.

    The execution barrier checks current liveness before acting on this batch lane reading;
    the ranker originally selected open postings, but they can close while the run is working.

    T44's `seniority_above_band` is computed HERE and passed in, rather than re-derived inside
    `review_gate.classify`: the scheme/band/tier/catalog inputs are config- and profile-dependent
    and do not belong to a pure classifier. `rank.title_band` holds that derivation and the
    standing queue's read shares it, so the lane a lead lands in here cannot disagree with the
    band the shortlist showed for it OR with the lane `sync_queue` later files its folder under.
    Left uncomputed the flag would default False forever, and a rule that cannot fire is a
    monitoring failure, not conservatism — which is exactly what had happened on the standing
    side, where four readers took the default (T109).
    """
    if not leads:
        # No leads is not a staleness reading: nothing was looked up, so the honest count is 0.
        # Nor is it a tenant-assumption reading: no gate was applied to anything.
        return {}, 0, None
    posting_ids = [p.posting_id for p in leads]
    with engine.connect() as conn:
        identity = current_identity(conn, settings)
        profile_hash, rules_hash = identity if identity is not None else (None, None)
        versions = current_posting_versions(conn, posting_ids)
        version_ids = [v.posting_version_id for v in versions.values()]
        flags = current_requirement_flags(conn, version_ids, profile_hash, rules_hash)
        verdicts = current_verdicts(conn, version_ids, profile_hash, rules_hash)
        # 0-B (D-489): the FINAL GATE's verdict, through the SAME read `delivered_unapplied`
        # makes -- same version list, same facts, judge and catalog -- so the lane this run
        # tailors for can never disagree with the one `sync_queue` files the folder under. Keyed
        # on the judge's inputs rather than the identity (T161): moving only the queue's read
        # would split the two lanes on every lead after a rules-only re-key.
        facts, target_band = current_judge_inputs(conn, settings)
        gate_verdicts = current_gate_verdicts(
            conn, version_ids, facts, load_rules(settings.config_dir), model=settings.gate.model,
            effort=gate_effort_key(settings.gate.effort), target_band=target_band,
        )
        # T151. HOW MANY leads the gate read found NOTHING for, counted beside the read itself
        # rather than re-derived later, so the number and the lane decision cannot disagree.
        #
        # This is the instrument D-537 was missing. The read FAILS OPEN, so a lost reading does
        # not merely fail to ADD a hold -- it RELEASES every hold the stored rows were carrying,
        # silently. 117 leads were measured moving out of `_review` into the apply lane that way
        # when the read was still identity-scoped and a catalog re-key hid every row. Since T161
        # a catalog or policy re-key hides nothing; what still does is a changed fact, a new
        # `gate.model`, a gate policy or prompt bump, or a lead the judge never reached.
        #
        # Counted on `gate_verdicts`, NOT on `gate_seniority`: the seniority dict is `{}` by
        # construction whenever `gate.seniority_hold` is off (just below), which would report every
        # lead absent on a run where nothing is wrong. And membership, never `.get(...) is None`
        # -- the return is `dict[int, str | None]` and a present-but-None value is a REAL row.
        #
        # Keyed on `posting_id`: both reads take `version_ids` but remap through
        # `_posting_by_version` before returning, so the dict is posting-keyed.
        readings_absent = sum(1 for p in leads if p.posting_id not in gate_verdicts)
        # The runner's twin of `delivery_queries`' gate point: same flag, same inert default, so
        # the lane this run tailors for cannot disagree with the one `sync_queue` files under.
        gate_seniority = (
            current_level_readings(
                conn, version_ids, facts, model=settings.gate.model, target_band=target_band,
                config_dir=settings.config_dir,
            )
            if settings.gate.seniority_hold
            else {}
        )
        # T91. Read from the CACHE, not fetched: the network pass runs on the `_sync_queue` path
        # in this run's `finally`. The SAME function `delivered_unapplied` calls, so the lane this
        # run tailors for cannot disagree with the one `sync_queue` files the folder under. Not
        # keyed on the profile at all, unlike the three reads above it -- the application form is
        # a fact about the requisition, not about this user's profile or the rules catalog.
        form_questions = form_question_hits(conn, versions)
        # T119. The SAME function `delivered_unapplied` calls, so the lane this run tailors for
        # cannot disagree with the one `sync_queue` files the folder under. It is near-always
        # empty here — `top_cmd`'s rank-time suppression keeps a job with a live `built`
        # disposition out of `ranked.visible` — and it is computed anyway rather than passed a
        # `False`, because a rule that cannot fire from one of its two call sites is the drift
        # T109 was written to stop, and the suppression is a ranker policy this gate must not
        # silently depend on. The posting rows are read ONCE and serve both this and the
        # locations below; `job_id` is NOT NULL for anything the scanner wrote (the
        # `postings_job_required_*` triggers), so the guard drops nothing reachable.
        posting_rows = conn.execute(
            select(postings.c.id, postings.c.job_id, postings.c.locations_json).where(
                postings.c.id.in_(posting_ids)
            )
        ).all()
        revised = revised_since_build_ids(
            conn,
            {
                int(row.id): int(row.job_id)
                for row in posting_rows
                if row.job_id is not None
            },
            judge=gate_verdicts,
            now=utcnow(),
        )
        # T430, read for the reason `revised` above is: the standing queue withdraws both seniority
        # readings for these jobs, and this lane may never disagree with that one.
        marked = not_senior_job_ids(conn)
        not_senior = {
            int(row.id)
            for row in posting_rows
            if row.job_id is not None and int(row.job_id) in marked
        }
        locations_by_posting = {
            int(row.id): tuple(
                str(loc) for loc in (row.locations_json or []) if str(loc).strip()
            )
            for row in posting_rows
        }
        # T44. (provider, slug) is the key `title_band` looks its per-company level schemes up
        # under, so the band is read against the company's OWN ladder where it has one.
        company_of = {
            int(row.id): (str(row.provider), str(row.slug))
            for row in conn.execute(
                select(postings.c.id, companies.c.provider, companies.c.slug)
                .join(companies, postings.c.company_id == companies.c.id)
                .where(postings.c.id.in_(posting_ids))
            ).all()
        }
        profile_row = get_profile(conn)
    # T44's four inputs, resolved once. `title_band_reader` is the ONE derivation, shared with
    # the standing queue's own read, so the lane this run tailors for and the lane `sync_queue`
    # files the folder under cannot disagree about a band.
    target_band = profile_target_band(profile_row)
    band_reader = title_band_reader(settings, target_band)
    target_countries = (
        () if profile_row is None else tuple(profile_row.target_countries_json)
    )
    # T185 (DESIGN-T183 A2). Attributed from the reason `classify` returns, never re-derived, so
    # the report and the lane cannot disagree. A lead held by a reason ranked above a gate's own
    # is still counted as considered by it, and not as fired.
    tenant = TenantAssumptionTally(
        ungrounded_reasons(
            field=declared_field(load_role_taxonomy(settings.config_dir)),
            taxonomy_field=load_taxonomy(settings.config_dir).field,
            field_tiers=band_reader.catalog.fields.keys(),
            target_seniority_band=target_band,
            seniority_hold=settings.gate.seniority_hold,
            target_countries=target_countries,
        )
    )
    role_taxonomy = load_role_taxonomy(settings.config_dir)
    result: dict[int, tuple[str, int | None]] = {}
    for posting in leads:
        posting_version = versions.get(posting.posting_id)
        posting_version_id = (
            None if posting_version is None else posting_version.posting_version_id
        )
        posting_flags = flags.get(posting.posting_id, NO_REQUIREMENT_FLAGS)
        decision = classify(
            verdict=verdicts.get(posting.posting_id),
            locations=locations_by_posting.get(posting.posting_id, ()),
            role=taxonomy_role_verdict(posting.title, role_taxonomy)[0],
            seniority_above_band=posting.posting_id not in not_senior
            and band_reader.above_band(posting.title, company_of.get(posting.posting_id)),
            experience_unconfirmed=posting_flags.experience_unconfirmed,
            eligibility_unconfirmed=posting_flags.eligibility_unconfirmed,
            no_requirement_rows=posting_flags.no_requirement_rows,
            judge_verdict=gate_verdicts.get(posting.posting_id),
            judge_seniority_above_band=(
                posting.posting_id not in not_senior
                and gate_seniority.get(posting.posting_id) == "no"
            ),
            # A lead delivered for the FIRST time is not yet in the cache and IS tailored;
            # the sweep in this run's `finally` then finds its hard stop and `sync_queue`
            # files the folder under `_review`. One render once per lead, never the wrong
            # lane.
            form_question_hit=form_questions.get(posting.posting_id),
            revised_since_build=posting.posting_id in revised,
            # The ranker already gave each lead here one of its employer's places
            # (`SlateLimits`, T451), so no lead on this slate is past its limit.
            application_limit_reached=False,
            # Nor a shared ad: the ranker held those too.
            shared_ad=False,
            # Nor is any an old job on a dormant board: the ranker held those (T452).
            dormant_board=False,
            posting_closed=False,
            target_countries=target_countries,
        )
        result[posting.posting_id] = (decision.lane, posting_version_id)
        # Only the gates this decision REACHED are counted: `classify` returns at the first
        # hold, so a lead the form question or the verdict stopped was never put to the
        # location, role or judge gates (T185 review).
        reason = decision.reason
        if review_gate_reached("location", reason):
            tenant.observe("location", fired=reason == "non_us_location")
        if review_gate_reached("role", reason):
            tenant.observe(
                "role",
                # `role_gate_unmeasured` occurs only while ungrounded, so it moves
                # `fired_on_default` and never the grounded `fired` (T224).
                fired=reason in ("role_vetoed", "role_unconfirmed", "role_gate_unmeasured"),
                # T184: no taxonomy file — the gate held the lead without reading a field.
                own_abstain=(
                    "missing_profile_field:role_taxonomy"
                    if reason == "role_gate_unmeasured" else None
                ),
            )
        if review_gate_reached("judge_seniority", reason):
            seniority_fit = gate_seniority.get(posting.posting_id)
            tenant.observe(
                "judge_seniority",
                fired=reason == "seniority_judged_above_band",
                own_abstain=(
                    None if seniority_fit in ("yes", "no")
                    # No gate row at all is `gate.readings_absent`, not a judge that read
                    # "unclear"; the two must not share a label.
                    else "reading_absent" if seniority_fit is None
                    else "seniority_fit_unclear"
                ),
            )
    return result, readings_absent, tenant


def _abandon_unattempted(summary: PipelineSummary, remaining: Sequence[RankedPosting]) -> None:
    """Give every lead the aborted projection stage never reached a terminal accounting.

    `remaining` is the lead the run-scoped cause surfaced on, plus every lead behind it — none of
    them was projected, and before this they were counted nowhere. The funnel's projection stage
    still declares it entered at the ranker's shortlist, so `entered == advanced + drops` failed on
    exactly this path: a fourth case outside the three the design promises are exhaustive (flag
    absent, preflight refused, balanced run).

    `NOT_ATTEMPTED` is not a diagnosis. The typed cause is `summary.projection_availability` and
    `fatal` states it once for the whole run; this only says these leads never got a turn. The ids
    go onto `projection_failed_ids` for the same reason every other non-`PROJECTED` outcome's do —
    the counter and the id list are read as one set, and a reader comparing their sizes must not
    find them disagreeing. Nothing downstream is changed by that on this path: `_cohort_guard`, the
    all-failed fatal and `folders_reconcile` all run only while `summary.fatal is None`.
    """
    for posting in remaining:
        summary.projection_outcomes[ProjectionLeadOutcome.NOT_ATTEMPTED] += 1
        summary.projection_failed_ids.append(posting.posting_id)


def _abandon_unattempted_if_projected(
    summary: PipelineSummary,
    projection_ctx: ProjectionRunContext | None,
    remaining: Sequence[RankedPosting],
) -> None:
    """`_abandon_unattempted`, but only when there is a projection stage whose balance to close.

    The tailor loop's three run-scoped `break`s predate `--project` and fire on an authored run
    too, where `projection_outcomes` must stay EMPTY — a `not_attempted` count there would
    materialise a stage that never ran. `projection_ctx` is the same object the loop reads to decide
    whether to project at all, so the guard cannot drift from the condition it guards.
    """
    if projection_ctx is None:
        return
    _abandon_unattempted(summary, remaining)


def _projection_scope(exc: Exception) -> ProjectionAvailability | ProjectionLeadOutcome:
    """Route one projection failure raised INSIDE the per-lead loop by scope, then classify it.

    Scope first, deliberately. Both classifiers refuse the other's scope by raising
    (`projection/run.py`), which is what makes a routing mistake loud — so a loop that called
    `classify_lead_outcome` on everything would abort the run with the classifier's own
    `AssertionError` instead of recording a typed fatal. Three run-scoped causes really do surface
    here rather than at the preflight, because `select()` raises them while building ONE lead:
    `PINNED_SET_COMPILE_FAILED`, `PINNED_SET_EXCEEDS_BUDGET` and `COMPILE_INFRASTRUCTURE_FAILURE`.

    A member is read out of `ISSUE_SCOPE` only to decide WHICH classifier to ask; the answer always
    comes from the classifier, so the guard that fails on a row whose value type and classifier
    disagree still runs. Anything that is not a `ProjectionError` is run-scoped or unclassified by
    construction (`classify_lead_outcome` takes only this package's own refusals), so it goes to
    `classify_availability` — which raises rather than inventing a bucket for an unmapped type, and
    that raise is correct: it reaches the crash handler, which records `fatal` and re-raises.
    """
    if isinstance(exc, ProjectionError) and isinstance(
        ISSUE_SCOPE.get(exc.violation.issue), ProjectionLeadOutcome
    ):
        return classify_lead_outcome(exc)
    return classify_availability(exc)


def _projection_unavailable(availability: ProjectionAvailability, detail: str) -> str:
    """The one operator sentence for a run-scoped projection refusal.

    Both sites that can raise one — the preflight, and the run-scoped arm of the per-lead loop —
    resolve through the same closed catalog, so they owe the operator the same remedy. They wrote
    it separately before, and only the preflight's copy carried the remedy: a `bundle_unreadable`
    that surfaced from the loop instead told the operator what had happened and nothing about how
    to get out of it, for a cause identical to one the preflight explains. Which site a run-scoped
    member happens to surface from is an accident of timing, so it may not decide how much the
    operator is told.

    The member is the typed outcome and nothing classifies behaviour by reading this string;
    `detail` is the free-text context the site has and the other does not.
    """
    return (
        f"projection unavailable: {availability.value} ({detail}); "
        "run `boardwatch profile-bundle approve-projection` after fixing what that names, "
        "or drop --project to run from the authored résumé"
    )


def _cohort_guard(
    visible_ids: frozenset[int], lead_ids: frozenset[int], failed_ids: frozenset[int]
) -> str | None:
    """P3 item 9 — every SHORTLISTED candidate must reach a terminal state: a lead or a tailor
    failure. `visible_ids - (lead_ids | failed_ids)` is the unaccounted set; comparing SETS
    rather than `len(visible) == len(lead) + len(failed)` is deliberate — a compensating bug
    (one candidate lost, a different one double-counted as a lead) balances the count identity
    but cannot hide inside a set difference.
    """
    unaccounted = visible_ids - (lead_ids | failed_ids)
    if unaccounted:
        ids = ", ".join(str(posting_id) for posting_id in sorted(unaccounted))
        return f"cohort incomplete: {len(unaccounted)} shortlisted candidates unaccounted: {ids}"
    return None


class ZeroOutputReconciliationError(RuntimeError):
    """A run-scoped suppression twin exceeded the this-run candidate count — a counting bug in
    the ranker/liveness attribution, surfaced loudly rather than clamped (P3 item 5 / B5)."""


def _zero_output_guard(
    candidate_judged_this_run: int,
    handled_this_run: int = 0,
    applied_this_run: int = 0,
    duplicate_this_run: int = 0,
    dead_this_run: int = 0,
    gate_rejected_this_run: int = 0,
    live_text_rejected_this_run: int = 0,
) -> str | None:
    """P3 item 5 (B5) — 0 leads is provably right IFF every candidate THIS run judged
    (`eligible`/`uncertain`) was either delivered or honestly SUPPRESSED (already built/skipped/
    seen, already applied, a provable duplicate, or gone). All four explainers are RUN-scoped
    (D-282): the corpus-scoped `hidden_*` buckets are an exhaustive partition and can explain any
    empty day, so a clause built from them can never fire. A rejection (hard-filter, non-SWE,
    over-seniority, below-cutoff) is NOT an explainer — a filter or cap that ate the whole
    shortlist is exactly the silent empty day this guard exists to catch (D-246).

    `candidate_judged_this_run` counts `eligible` AND `uncertain` (both CAN become leads;
    `ineligible` cannot), run_id-attributed (not a cross-run handled ledger): a steady-state day
    where every candidate posting is a cache hit from a PRIOR run has this at 0 and is honest.

    A final-gate `ineligible` IS an honest suppression by this standard and is the fifth
    explainer (T131). The keystone requires such a verdict to carry a quoted span from the frozen
    JD, so the judge did its job and named its evidence — that is the opposite of a filter
    silently eating the shortlist. Without it, one new candidate plus one valid gate rejection
    produced a FALSE fatal and withheld the heartbeat on a run that behaved correctly.

    Each of the five twins is a run-scoped SUBSET of the candidates judged this run, and the
    five subsets are disjoint — a posting leaves the ranker at exactly one `continue`, and
    `dead` is a post-rank fate of a posting that was surfaced, disjoint from the three
    suppressions that `continue` before surfacing. `gate_rejected` is a post-rank fate too, so
    it is disjoint from those three by the same argument; against `dead`, its nearest neighbour,
    the caller CONSTRUCTS disjointness by removing the dead ids rather than arguing it, because
    these are counts and an overlap would be subtracted twice and underflow.

    A lead the rules rejected on its live page (T453) is the sixth, for the gate's reason, and is
    disjoint from the rest: it was `alive`, and it left the slate before the gate saw it.

    `unexplained` is what is left after subtracting all six; a negative value is a counting bug
    and raises `ZeroOutputReconciliationError` rather than being silently clamped to 0.
    """
    unexplained = (
        candidate_judged_this_run
        - handled_this_run
        - applied_this_run
        - duplicate_this_run
        - dead_this_run
        - gate_rejected_this_run
        - live_text_rejected_this_run
    )
    if unexplained < 0:
        raise ZeroOutputReconciliationError(
            f"run-scoped suppression twins ({handled_this_run}+{applied_this_run}+"
            f"{duplicate_this_run}+{dead_this_run}+{gate_rejected_this_run}+"
            f"{live_text_rejected_this_run}) exceed candidates judged this run "
            f"({candidate_judged_this_run})"
        )
    if unexplained > 0:
        return (
            f"empty day not provably right: {unexplained} of {candidate_judged_this_run} "
            "candidate postings judged this run were neither delivered nor honestly suppressed"
        )
    return None


def _slate_size(leads: Sequence[RankedPosting], *, top_n: int, ceiling: int) -> int:
    """How many of the post-gate survivors the run delivers.

    `ceiling <= top_n` — the default 0 among them — is the fixed `top_n` slate that shipped.
    Above it, the slate holds every decided-good lead (tier 0-1, stamped by the ranker, never
    re-derived here) up to the ceiling, and never fewer than `top_n`. `leads` is in ranker order,
    tier first, so the tier 0-1 leads are its prefix and slicing to this size keeps them all.
    """
    if ceiling <= top_n:
        return top_n
    decided_good = sum(1 for posting in leads if posting.tier <= 1)
    return min(ceiling, max(top_n, decided_good))


def _reduce_gate_stage(
    summary: PipelineSummary,
    gate_result: GateStageResult,
    stage_errors: list[str],
    console: Console,
) -> None:
    """The judge stage's reduction onto the run (F10's first extraction, T139): the ONLY writer of
    the `summary.gate_*` counters `run_gate_stage` reports and of its notes, which go to the
    console, to `stage_errors` (the `runs` row) and to `summary.errors` (the funnel).

    Called where the notes loop always sat — after the T63 cut and the stage's console summary
    line — so each note still prints BELOW that line. The counters land a few statements later
    than their copies used to, which nothing between the two points reads. Three `gate_*` fields
    are deliberately not written here: `gate_beyond_slate` belongs to the cut,
    `gate_readings_absent` to the lane split and `gate_refresh_*` to the T113 refresh, each
    measured by its own step.
    """
    summary.gate_judged = gate_result.judged
    summary.gate_eligible = gate_result.eligible
    summary.gate_ineligible = gate_result.ineligible
    summary.gate_uncertain = gate_result.uncertain
    summary.gate_failed_open = gate_result.failed_open_batches
    summary.gate_candidates = gate_result.candidates
    summary.gate_cached = gate_result.cached
    summary.gate_sent = gate_result.sent
    summary.gate_missing_items = gate_result.missing_items
    summary.gate_refused_items = gate_result.refused_items
    summary.gate_seniority_answered = gate_result.seniority_answered
    summary.gate_seniority_unclear = gate_result.seniority_unclear
    summary.gate_seniority_unreadable = gate_result.seniority_unreadable
    summary.gate_seniority_skipped = gate_result.seniority_skipped
    summary.gate_excluded_ids = sorted(gate_result.excluded_ids)
    for note in gate_result.errors:
        console.print(f"  ! {note}", markup=False)
        stage_errors.append(note)
        summary.errors.append(note)


def _record_shortlist_dispositions(
    engine: Engine,
    settings: Settings,
    summary: PipelineSummary,
    run_id: int,
    *,
    surfaced_job_ids: Sequence[int],
    stage_completed: bool,
) -> None:
    """Record every disposition this run earned, AFTER the tailor loop has run.

    Three tiers, all keyed on the posting's CANONICAL job — which `_regroup` has already settled
    this run, so a disposition covers the whole duplicate group rather than one member of it:

    - `built` for every tailored lead;
    - `skipped` for a refusal that is genuinely deterministic (see
      `LeadArtifactError.is_deterministic`);
    - `seen` for the rest of the shortlist, so tomorrow's run advances past what this one worked
      through.

    `stage_completed` gates the `seen` tier only. A stage that ended in a fatal never presented
    these jobs as anything, so suppressing them would hide leads on the strength of a crash; the
    permanent tiers stand either way, because each names work that actually happened.

    Monotonic throughout: `seen` cannot lower a job already `built`, and `record_disposition`
    writes nothing rather than downgrading.
    """
    posting_ids = [lead.posting_id for lead in summary.tailored] + summary.unshippable_ids
    if not posting_ids and not (stage_completed and surfaced_job_ids):
        return
    built_ids = {lead.posting_id for lead in summary.tailored}
    now = utcnow()
    # The policy and ledger reads must not precede a DEFERRED write-lock upgrade.
    with write_connection(engine) as conn, conn.begin():
        stamp = run_policy_version(conn, settings)
        anchors = job_anchors(conn, posting_ids)
        decided_jobs: set[int] = set()
        for posting_id in posting_ids:
            job_id = anchors.get(posting_id)
            if job_id is None:
                continue  # no anchor to key on; `postings.job_id` is NOT NULL by trigger
            is_built = posting_id in built_ids
            decided_jobs.add(job_id)
            record_disposition(
                conn,
                job_id,
                disposition="built" if is_built else "skipped",
                reason="lead_built" if is_built else "unshippable_artifact",
                policy_version=stamp,
                now=now,
                run_id=run_id,
            )
        if not stage_completed:
            return
        expires_at = now + timedelta(days=settings.seen_ttl_days)
        for job_id in surfaced_job_ids:
            if job_id in decided_jobs:
                continue  # already carries this run's permanent decision
            record_disposition(
                conn,
                job_id,
                disposition="seen",
                reason="surfaced",
                expires_at=expires_at,
                now=now,
                run_id=run_id,
            )


def _regroup(engine: Engine, suppressions: Sequence[Suppression]) -> tuple[int, list[str]]:
    """Move each suppressed posting onto its survivor's job. Returns (moved, messages).

    Refusals are returned as non-fatal messages, not swallowed: a group left ungrouped because a
    member's job carries an application is a correct outcome, but an invisible one is a leak. The
    same holds for a decision `apply_merges` declined to carry off a source that still has
    postings.
    """
    if not suppressions:
        return 0, []
    member_ids = sorted(
        {s.posting_id for s in suppressions} | {s.survivor_posting_id for s in suppressions}
    )
    messages: list[str] = []
    # The anchor and protection reads must not precede a DEFERRED write-lock upgrade (T292): a
    # commit landing between them would fail the move with `database is locked`, or plan it
    # against a protected set that has since changed.
    with write_connection(engine) as conn, conn.begin():
        plan = plan_regrouping(
            suppressions,
            job_anchors(conn, member_ids),
            protected_job_ids=protected_job_ids(conn),
            queue_action_job_ids=queue_action_job_ids(conn),
        )
        outcome = apply_merges(conn, plan.merges, identity_kind="exact_quad", now=utcnow())
    if outcome.refused_non_empty:
        messages.append(
            f"regroup: {outcome.refused_non_empty} source job(s) kept their live decision — "
            "still anchor postings after the move"
        )
    for refusal in plan.refusals:
        messages.append(
            f"regroup: group of posting {refusal.survivor_posting_id} left ungrouped "
            f"({refusal.reason}): {', '.join(str(p) for p in refusal.member_posting_ids)}"
        )
    return outcome.moved, messages


def _slug(company: str, posting_id: int) -> str:
    """A filesystem-safe folder name that stays unique when two roles share a company."""
    keep = [c.lower() if c.isalnum() else "-" for c in company]
    base = "".join(keep).strip("-") or "company"
    while "--" in base:
        base = base.replace("--", "-")
    return f"{base}-{posting_id}"


def run_pipeline(
    engine: Engine,
    settings: Settings,
    *,
    console: Console | None = None,
    top_n: int = DEFAULT_TOP_N,
    out_root: Path,
    resume_path: Path,
    skip_scan: bool = False,
    fresh_hours: int | None = None,
    project: bool = False,
    liveness_prober: LivenessProber | None = None,
    listing_prober: ListingProber | None = None,
    indeed_prober: IndeedStatusProber | None = None,
    form_fetcher: Fetcher | None = None,
    seed_fetcher: Fetcher | None = None,
    queue_root: Path | None = None,
    continue_scan: bool = False,
) -> PipelineSummary:
    """Run `_run_pipeline_leased` holding the scan lease for the WHOLE run (T133).

    Taken first — before the stale-run reap, the schema step and any run row — and released only
    after its `finally` (funnel, queue sync, morning, heartbeat) has run, so a contender, whether
    a second pipeline, `--no-scan` or a standalone `scan`, raises `ScanLockHeldError` having
    written nothing, and two runs never rank the same unhandled jobs into the same lead folders.
    """
    # The lease is released when this `with` exits, even if the lane daemon thread is still
    # fetching (an early return never joins it). Deliberate: since T37 that thread fetches only
    # and writes nothing to the store, so nothing it does needs the lease, and joining it or
    # extending the lease for it would spend the wall clock SP2 bought back.
    if fresh_hours is not None and (not skip_scan or fresh_hours < 1):
        raise ValueError("fresh_hours requires skip_scan and an integer >= 1")
    if continue_scan and skip_scan:
        raise ValueError("continue_scan continues a scan, so it cannot be combined with skip_scan")
    with scan_lease(settings), reporting_run_status(settings.data_dir, console) as status:
        summary = _run_pipeline_leased(
            engine,
            settings,
            status=status,
            console=console,
            top_n=top_n,
            out_root=out_root,
            resume_path=resume_path,
            skip_scan=skip_scan,
            fresh_hours=fresh_hours,
            project=project,
            liveness_prober=liveness_prober,
            listing_prober=listing_prober,
            indeed_prober=indeed_prober,
            form_fetcher=form_fetcher,
            seed_fetcher=seed_fetcher,
            queue_root=queue_root,
            continue_scan=continue_scan,
        )
        status.end(fatal=summary.fatal)
        return summary


def _run_pipeline_leased(
    engine: Engine,
    settings: Settings,
    *,
    status: RunStatus | None = None,
    console: Console | None = None,
    top_n: int = DEFAULT_TOP_N,
    out_root: Path,
    resume_path: Path,
    skip_scan: bool = False,
    fresh_hours: int | None = None,
    project: bool = False,
    liveness_prober: LivenessProber | None = None,
    listing_prober: ListingProber | None = None,
    indeed_prober: IndeedStatusProber | None = None,
    form_fetcher: Fetcher | None = None,
    seed_fetcher: Fetcher | None = None,
    queue_root: Path | None = None,
    continue_scan: bool = False,
) -> PipelineSummary:
    """Run scan → eligibility → tailor under one run row and return what each stage did.

    `continue_scan` (T353) continues the newest unfinished pipeline scan under its own run id,
    fetching only the boards it never committed, and runs the later stages under that id. A
    refusal raises `ScanResumeRefusedError` from the scan having written nothing.

    `queue_root=None` (the default) leaves `_sync_queue` reading `DEFAULT_QUEUE_ROOT` from this
    module's namespace at call time, exactly as before T5 (`run_cmd --queue-root` threads a value
    here; nothing else needs to).

    Raises ScanLockHeldError if another scan or run holds the lock. Nothing is written in that
    case, because `run_pipeline` takes the lease before anything here runs.

    `listing_prober=None` leaves T89's ATS list-API half of the death sweep unasked, reported as
    `companies_refused` rather than as a clean corpus. It is separate from `liveness_prober`
    because it answers a different question with a different unit — membership of a whole board,
    one GET per company — and because defaulting it to a real network client would let any test
    that supplies only a URL prober reach three live ATS APIs. `run_cmd` supplies both together.
    `indeed_prober=None` asks Indeed nothing by key, on the same reasoning (D-800).
    `form_fetcher=None` skips the Greenhouse application-form sweep (T91) and reports it as
    UNMEASURED, on exactly the reasoning `liveness_prober` below carries: it is passed in rather
    than built here so that WHICH HOSTS get asked is the caller's decision, and so that a caller
    that supplies neither makes no request of its own. `run_cmd` always supplies one.

    `liveness_prober=None` skips the liveness check (P6 item 6) and reports it as UNMEASURED,
    not as zero dead. Passed in rather than built here so that *which URLs get probed* is the
    caller's decision — `run_cmd` always supplies one. This does **not** make the pipeline
    offline: the scan stage fetches every configured board and is by far its largest network
    consumer, so `liveness_prober=None` is not an offline mode. `skip_scan=True` plus no prober
    is.

    `project=True` renders each lead from the career-profile bundle's projection instead of the
    authored résumé, and REFUSES the whole run — before any lead earns a ledger disposition — when
    the projection cannot be resolved. Never a fallback to the authored résumé: a fallback
    *succeeds*, so every lead would enter `summary.tailored`, every one of those would earn a
    permanent `built` disposition, and re-approving projection could never recover them.

    A projection that fails for ONE lead counts its outcome in `summary.projection_outcomes`,
    records a non-fatal error and skips that lead: the run continues and the lead stays reachable
    tomorrow. A RUN-scoped cause that surfaces inside the loop — `select()` raises three of them
    while building a single lead — stops the stage with `fatal` instead, because every remaining
    lead would fail on it identically.
    """
    console = console or Console()
    # Deferred: top_cmd imports from the CLI layer, and importing it at module scope makes
    # pipeline -> cli -> pipeline a cycle the moment run_cmd imports this.
    from boardwatch.cli.top_cmd import NoProfileError, rank_open_postings, readmit

    # T137's code provenance, read FIRST (F11). `_capture_run_start` runs after the scan returns,
    # about an hour in, and a checkout moved in between would be reported as the code that ran.
    # Guarded here rather than there: it is reporting, so any failure costs the commit field.
    try:
        start_code = read_code_provenance()
    except Exception as exc:  # noqa: BLE001 - provenance must never fail a run
        console.print(f"  ! code provenance not recorded: {exc}", markup=False)
        start_code = None

    # P3 slice 2 (D-046): drain any crashed/killed prior run before minting this one's row.
    # Never touches the row this run is about to create (it doesn't exist yet). Swallowed and
    # logged, mirroring `_emit_funnel` below: a drain failure must never block a new run.
    # Skipped on `continue_scan`: a refused resume writes nothing, and the next fresh run reaps.
    if not continue_scan:
        try:
            reap_stale_runs(engine, older_than=timedelta(hours=settings.reap_stale_after_hours))
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            console.print(f"  ! stale-run reap failed: {exc}", markup=False)

    # Started BEFORE the scan, so the scan is the first mark rather than untimed work the
    # run's own artifact cannot see.
    clock = _StageClock(None if status is None else status.stage_done)
    scan_summary = None
    # SP2: the lane stage's ONE background thread, started as soon as the run row exists (from
    # `on_run_started`, called by the scan INSIDE its lock) so its network work overlaps the
    # scan instead of paying for both serially. `None` on `skip_scan` — there is no scan to
    # overlap, so that branch keeps calling `_run_lanes` inline where it always has. Joined
    # below at the point the lane stage has always sat: after the `--project` preflight, before
    # the death-probe sweep that depends on its sightings.
    #
    # A run that returns BEFORE that join point never joins this thread at all. FOUR ways to get
    # there, not the two originally named: a systemic scan outage; a refused `--project`
    # preflight; `run_scan` itself RAISING after `on_run_started` already fired (its call sits
    # outside the try below and `scan/coordinator.py` re-raises — a Ctrl-C during the ~107-minute
    # scan is the realistic one); and any exception between the scan and the join reaching the
    # `except BaseException` handler, which also re-raises. All four now land no lane rows, which
    # is the chosen consequence below; only the outage case has a test. Joining at any of them
    # would spend the wall clock this whole change exists to buy back. `daemon=True` is what
    # makes not joining free: the thread outlives the function call rather than blocking the
    # process on it.
    #
    # T37: the thread FETCHES ONLY, so what it outlives with is paced network work and no store
    # write at all — `_apply_lanes` runs at the join, on this thread. The stated consequence, and
    # it is chosen rather than discovered: **a run that returns before the join lands no lane
    # rows.** SP2 had them landing in the background attributed to a run that then exited 1; that
    # is the attribution this removes, and it restores exactly the pre-SP2 outcome, in which a
    # refused run reached the inline lane call and never ran it. A refused run delivers nothing
    # anyway, and the lane's own fetch is re-driven next run — the seeds are re-queued uncharged
    # for precisely this case (`_persist_seed_work`). What a refusing run now costs that it did
    # not before is the background network alone.
    lane_thread: Thread | None = None
    # D-846: a second thread that fetches only, chained behind the first. Never joined on an early
    # return either; the `finally` below tells it to stop.
    head_start: LinkedInHeadStart | None = None
    lane_stage_result: list[tuple[list[_LaneFetch], list[str], float]] = []
    if not skip_scan:
        console.print("[bold]scan[/bold]")

        lane_console = console

        def _start_lane_stage(started_run_id: int) -> None:
            nonlocal lane_thread, head_start
            if status is not None:
                status.set_run(started_run_id)
            if not settings.lanes_enabled:
                return
            lane_console.print("[bold]lanes[/bold]")
            lane_thread = Thread(
                target=lambda: lane_stage_result.append(
                    _fetch_lanes_stage(engine, settings, started_run_id, console=console)
                ),
                daemon=True,
            )
            lane_thread.start()
            if (
                liveness_prober is not None
                and settings.death_probe_budget > 0
                and asks_linkedin_guest(settings)
            ):
                head_start = LinkedInHeadStart(
                    lambda: linkedin_pages(
                        engine,
                        run_id=started_run_id,
                        budget=settings.death_probe_budget,
                        ttl_hours=settings.death_probe_ttl_hours,
                        last_hosts=settings.death_probe_last_hosts,
                        ads_by_key=indeed_prober is not None,
                    ),
                    liveness_prober,
                    console=console,
                )
                head_start.start(after=lane_thread)

        # Not wrapped, and under the lease `run_pipeline` already holds: a second acquisition of
        # `scan.lock` from this process would contend with that one (T133).
        scan_summary = scan_under_lease(
            engine, settings, finish=False, on_run_started=_start_lane_stage, console=console,
            continue_scan=continue_scan,
        )
        run_id = scan_summary.run_id
        if head_start is not None and lane_thread is not None and lane_thread.is_alive():
            # The lanes outlast the scan, as they do for a user who watches few boards, so there is
            # no time beside it. The sweep then asks every page, as in a run without a scan: it
            # leaves out the jobs no lead holds only because they had a turn here (D-852).
            head_start.stop()
            head_start = None
    else:
        ensure_schema(engine)
        run_id = insert_run(engine, incremental=fresh_hours is not None, kind="delivery")
    if status is not None:  # a scan said it at `on_run_started` already; this is the id it ran
        status.set_run(run_id)
    clock.mark("scan")

    summary = PipelineSummary(run_id=run_id, fresh_hours=fresh_hours)
    first_seen_since = utcnow() - timedelta(hours=fresh_hours) if fresh_hours is not None else None
    # Computed before the try so the finally can write the funnel artifact into it even when
    # the run aborts partway — a crashed run is exactly when its funnel is worth having.
    day_dir = out_root / utcnow().date().isoformat()
    # Everything from here to finish_run is guarded: a run row whose finished_at stays NULL is
    # reported by `doctor` as still in progress forever, and accretes one more row per retry.
    # Ctrl-C during the multi-minute tailor loop is the likeliest way to hit this.
    stage_errors: list[str] = []
    # T366: the value model's shadow. Created at the gate, written in the finalize block.
    value_shadow: ValueShadow | None = None
    # T368: the post-gate survivor list. Created at the cut, written in the finalize block.
    slate_cut: SlateCutRecord | None = None
    try:
        if first_seen_since is not None:
            summary.gate_refresh_candidates = summary.gate_refresh_sent = None
            summary.gate_refresh_pending_after = None
            summary.gate_backlog_candidates = summary.gate_backlog_sent = None
            summary.gate_backlog_unjudgeable = None
            summary.gate_backlog_judged = summary.gate_backlog_eligible = None
            summary.gate_backlog_ineligible = summary.gate_backlog_uncertain = None
            summary.gate_backlog_failed_open = summary.gate_backlog_breaker_skipped = None
            with engine.connect() as conn:
                summary.no_fresh_postings = conn.execute(
                    select(postings.c.id).where(
                        postings.c.status == "open", first_seen_since_clause(first_seen_since)
                    ).limit(1)
                ).first() is None
            if summary.no_fresh_postings:
                console = Console(quiet=True)
        if summary.no_fresh_postings:
            return summary
        # T164. Ahead of even T137's capture: a stale `profile.taxonomy_version` refreshes
        # `skills_json` inside the ranker's own preflight (`extract/preflight.py:run_preflight`),
        # further down this same try. Doing that refresh HERE first, and passing its result
        # through, means the start identity below reads the profile the ranker will also read —
        # never the stale row it is about to overwrite — so a taxonomy bump alone can no longer
        # manufacture a `profile_row_hash` drift between this reading and the funnel's end one.
        #
        # Fails OPEN to False. The ranker's preflight re-checks the refresh on every run, so an
        # unreadable taxonomy or a contended UPDATE then fails (or succeeds) THERE, exactly as
        # before T164: it costs no stage that ran before it and still leaves T137's capture first.
        try:
            profile_taxonomy_refreshed = refresh_profile_taxonomy(
                engine, load_taxonomy(settings.config_dir)
            )
        except Exception:  # noqa: BLE001 - the ranker's own preflight re-runs it and owns the failure
            profile_taxonomy_refreshed = False
        # T137. FIRST, so a run that goes fatal below still publishes what it ran as and on.
        _capture_run_start(
            engine,
            settings,
            console,
            summary,
            code=start_code,
            boards_attempted=scan_summary.companies if scan_summary is not None else 0,
            skip_scan=skip_scan,
            project=project,
            liveness_prober=liveness_prober is not None,
            top_n=top_n,
        )
        if scan_summary is not None:
            summary.scan_postings_seen = scan_summary.postings_seen
            summary.scan_open_postings = scan_summary.open_postings
            summary.scan_boards_failed = scan_summary.failed
            summary.scan_boards_complete = scan_summary.complete
            summary.scan_new = scan_summary.new
            summary.scan_closed = scan_summary.closed
            summary.scan_empty_complete_guarded = scan_summary.empty_complete_guarded
            # CLAUDE.md's fail-safe table: "systemic outage => fatal (prevents the silent
            # empty day)". `is_systemic_scan_outage` (D-037) is the same predicate
            # `coordinator.py`'s standalone scan uses, so the two can never disagree on the
            # same event. Note this reads the outcome, not a status field. The SENTENCE is
            # shared for the same reason the predicate is: both callers persist it, and the
            # row a reader reaches for should not depend on which command wrote it.
            attempted = scan_summary.companies
            if is_systemic_scan_outage(
                attempted=attempted,
                complete=scan_summary.complete,
                unchanged=scan_summary.unchanged,
                partial=scan_summary.partial,
                head=scan_summary.head,
            ):
                summary.fatal = systemic_scan_outage_reason(attempted)
            # NOT added to stage_errors: the scan stage already persisted these into
            # errors_json itself, and finish_run appends. Passing them again would record
            # every scan error twice and make any per-run error count uninterpretable.
            summary.errors.extend(scan_summary.errors)

        if summary.fatal is not None:
            stage_errors.append(f"scan: {summary.fatal}")
            summary.errors.append(f"scan: {summary.fatal}")
            return summary

        # P5a — the `--project` preflight. HERE, after the scan outcome and BEFORE the ranker call
        # below, and the position is the guarantee rather than a preference: the ranker is invoked
        # with `record_surfaced=False` and every shortlist disposition is deferred to
        # `_record_shortlist_dispositions` after the tailor loop, so nothing between this point and
        # that call has written one. `_zero_output_guard` and `_cohort_guard` cannot stand in for
        # this — both run AFTER that write, and both need a ranked cohort this run will not have.
        #
        # Fail-closed, never a fallback to the authored résumé. A fallback *succeeds*, so every
        # lead enters `summary.tailored`, `built_ids` is derived from exactly that set, and each
        # lead earns a PERMANENT `built` the ledger suppresses on every later run — re-approving
        # projection could not recover them. Refusing first is what makes re-approval a real drain.
        #
        # The honest limit: *no LEAD DISPOSITION* is achievable; *nothing recorded at all* is not.
        # The `runs` row already exists (`scan/coordinator.py` creates it inside the scan lock) and
        # a scan that ran has already written posting versions and events. The claim is scoped to
        # lead dispositions, which is exactly what the drain needs.
        #
        # `return`, never a bare one: only `fatal` decides the persisted status
        # (`finish_run(..., status=RUN_FAILED if summary.fatal is not None ...)` below) and only
        # `fatal` makes `run_cmd.py` exit 1. A return that left it None would write `status=ok` and
        # exit 0 having produced nothing — the run reporting success while producing nothing that
        # P3's gate forbids.
        projection_ctx: ProjectionRunContext | None = None
        if project:
            # One clock reading for the whole run, from the same clock the `runs` row uses. Not
            # cosmetic: `as_of` feeds effective-fact resolution, so it decides WHICH facts render.
            # Re-read per lead, a run crossing midnight UTC would render two leads from two
            # different fact sets and no digest over either résumé could detect it.
            as_of = utcnow().date()
            try:
                projection_ctx = resolve_projection_run(
                    engine,
                    settings,
                    bundle_root=resolve_bundle_root(settings.config_dir, None),
                    declaration_path=settings.config_dir / "projection.yaml",
                    as_of=as_of,
                )
                summary.projection_availability = ProjectionAvailability.AVAILABLE
            except Exception as exc:
                # Classified, never swallowed. A bare `except Exception` is safe ONLY because
                # `classify_availability` raises on an unmapped type: an unrecognised failure
                # surfaces loudly instead of becoming a silent wrong bucket. Letting that raise
                # propagate is correct — the crash handler below sets `summary.fatal` before
                # re-raising, so the run still records `failed`.
                #
                # The member is the typed outcome; the string below is the operator's sentence
                # about it and nothing classifies behaviour by reading it.
                availability = classify_availability(exc)
                summary.projection_availability = availability
                summary.fatal = _projection_unavailable(availability, str(exc))
                message = f"projection: {summary.fatal}"
                stage_errors.append(message)
                summary.errors.append(message)
                return summary
        clock.mark("projection")

        # The lane stage (JD-acquisition spec §4) — additive breadth, run before the ranker so
        # that a posting a lane discovers is judged by THIS run rather than by tomorrow's. It
        # reaches employers no ATS provider can and lands their postings through the SAME
        # `apply_board` every provider uses, so every persistence invariant is inherited rather
        # than restated.
        #
        # SP2: unless `skip_scan`, the stage's own network work already STARTED back when the
        # scan minted the run row (`lane_thread`, above) — this is the JOIN, at the point the
        # stage has always sat: after the `--project` preflight (so a refused projection never
        # has to wait on it) and before the death-probe sweep, which depends on the lanes having
        # re-sighted whatever they could find.
        #
        # T37: the APPLY happens HERE, not on that thread. `apply_board` is the pipeline's single
        # writer and the scan is calling it right up until the join, so a lane applying from the
        # daemon thread was a second concurrent writer — `_apply_lanes` records what that cost.
        # The apply is serial wall clock the join no longer avoids (run 3: 5.9 s against a 352 s
        # lane stage and a 6,419 s scan), and buying the fetch overlap was always the point.
        #
        # `stage_durations["lanes"]` is therefore the residual wait for a thread that may already
        # be done, PLUS that apply — and `lane_elapsed`, carried onto every `LaneReport`
        # (`stage_elapsed_seconds`), is what still answers "how long did the lane stage take".
        # It sums the two halves rather than timing one span because the fetch half ran on
        # another thread: they are strictly sequential, so the sum is exact, but no single clock
        # reading spans them.
        #
        # `skip_scan` has no scan to overlap and keeps the original inline call.
        #
        # No `fatal` path either way. `_apply_lanes` catches per lane and returns what went
        # wrong, because a lane is additive: the corpus without it is exactly the corpus this
        # pipeline has always ranked, so a dead aggregator costs the run its extra reach and
        # nothing else.
        lane_reports: list[LaneReport]
        lane_errors: list[str]
        lane_elapsed: float | None
        if fresh_hours is not None:
            lane_reports, lane_errors, lane_elapsed = [], [], None
        elif not skip_scan:
            if lane_thread is not None:
                lane_thread.join()
                lane_fetches, fetch_errors, fetch_elapsed = lane_stage_result[0]
                apply_started = perf_counter()
                lane_reports, apply_errors = _apply_lanes(engine, run_id, lane_fetches)
                lane_errors = [*fetch_errors, *apply_errors]
                lane_elapsed = fetch_elapsed + (perf_counter() - apply_started)
            else:
                lane_reports, lane_errors, lane_elapsed = [], [], None
        else:
            if settings.lanes_enabled:
                console.print("[bold]lanes[/bold]")
            lane_reports, lane_errors = _run_lanes(engine, settings, run_id, console=console)
            lane_elapsed = None
        summary.lanes.extend(
            replace(report, stage_elapsed_seconds=lane_elapsed) for report in lane_reports
        )
        stage_errors.extend(lane_errors)
        summary.errors.extend(lane_errors)
        clock.mark("lanes")

        # D-325 — the measured-death sweep, HERE: after the lanes have re-sighted whatever they
        # could find (a positive sighting clears a strike in `_apply_listed`) and before the
        # ranker, so a posting proved dead this run leaves the pool this run rather than next.
        #
        # The population is `companies.watched = 0` — the rows for which no board scan can ever
        # produce an absence signal (D-314) — and the only evidence that closes one is the stored
        # URL itself answering a non-redirect 404/410, twice, in different runs.
        #
        # T89 gave it a SECOND, disjoint mechanism. `ashby`, `greenhouse` and `lever` rows leave
        # the URL candidate set and are answered by membership of their company's ATS list
        # endpoint instead, because on those hosts the URL probe was worse than blind: a dead
        # Ashby posting answers 200 with an empty shell and a dead Greenhouse posting redirects
        # to a 200, so the probe took its `alive` branch and ZEROED the strikes the row had
        # earned. 12.6% of the open rows on 60 such companies were absent from their own board.
        #
        # Reuses the SHORTLIST prober: `liveness_prober is None` means the operator asked for no
        # network liveness at all, and sweeping anyway would ignore that. It also means a run
        # that skips the check reports the sweep as UNMEASURED rather than as zero closed.
        #
        # No `fatal` arm, and caught rather than propagated: this is additive in the same sense a
        # lane is. The corpus without it is exactly the corpus this pipeline has always ranked,
        # so a sweep that dies costs the run its extra reach and nothing else. The report stays
        # `None` on failure — honest as "unmeasured", and deliberately understating any probes
        # that did land before the fault, because each posting commits in its own transaction.
        # D-690: the grnh.se backlog drain, on full runs only — a daytime delivery pass must not
        # spend five minutes of its window on board discovery. Placed before the death sweep so a
        # board resolved here is proposed in the same run it was fetched.
        if fresh_hours is None and not skip_scan:
            drain_errors = _drain_grnh_backlog(
                engine, settings, run_id=run_id, fetcher=seed_fetcher, console=console
            )
            stage_errors.extend(drain_errors)
            summary.errors.extend(drain_errors)

        if fresh_hours is None and liveness_prober is not None and settings.death_probe_budget > 0:
            # D-691: a wrapper whose only employer twin is closed is a suspicion worth asking
            # about first, never a close. The probe's own evidence decides, below.
            priority_ids = _closed_twin_priority(engine, console)
            swept_ads: dict[int, str] = {}

            def keep_ad(posting_id: int, result: Liveness) -> None:
                if result.ad_html is not None:
                    swept_ads[posting_id] = result.ad_html

            try:
                summary.death_probe = sweep_unwatched_deaths(
                    engine,
                    prober=liveness_prober,
                    listing_prober=listing_prober,
                    run_id=run_id,
                    budget=settings.death_probe_budget,
                    company_budget=settings.death_probe_company_budget,
                    ttl_hours=settings.death_probe_ttl_hours,
                    linkedin_can_close=asks_linkedin_guest(settings),
                    priority_ids=priority_ids,
                    last_hosts=settings.death_probe_last_hosts,
                    indeed_prober=indeed_prober,
                    workers=settings.scan_workers,
                    console=console,
                    head_start=head_start,
                    on_answer=keep_ad,
                )
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                message = f"death probe: sweep failed ({type(exc).__name__}: {exc})"
                stage_errors.append(message)
                summary.errors.append(message)
            else:
                probe = summary.death_probe
                guest = probe.linkedin_guest
                guest_suffix = (
                    f", linkedin guest: {guest['attempted']} attempted, "
                    f"{guest['http_200']} HTTP 200, "
                    f"{guest['http_404']} HTTP 404, {guest['other_non_200']} other non-200, "
                    f"{guest['no_response']} no response"
                    if guest is not None and guest["attempted"] > 0 else ""
                )
                left_due = 0 if probe.beside_scan is None else probe.beside_scan.left_due
                console.print(
                    f"death probe: {probe.attempted} of {probe.due} due probed, "
                    f"{probe.gone} gone, {probe.unknown} unknown, "
                    f"{probe.closed_by_url} closed "
                    f"({probe.budget_refused} refused by budget, "
                    f"{left_due} LinkedIn jobs no lead holds left due){guest_suffix}"
                )
                console.print(
                    f"death probe listings: {probe.companies_attempted} of "
                    f"{probe.companies_due} due companies asked, {probe.listing_absent} "
                    f"absent, {probe.listing_present} present, {probe.listing_unknown} "
                    f"unknown, {probe.closed_by_listing} closed "
                    f"({probe.companies_refused} refused by budget)"
                )
            if head_start is not None:
                head_start.finish()  # ended by the sweep already, unless the sweep failed first
                if head_start.error is not None:
                    message = (
                        f"death probe: LinkedIn's head start was cut short ({head_start.error})"
                    )
                    stage_errors.append(message)
                    summary.errors.append(message)
            # Before the eligibility pass below, which reads the stored text in this same run.
            live_errors, swept = _reject_by_live_text(engine, settings, swept_ads, console)
            summary.live_text_swept = len(swept)
            stage_errors.extend(live_errors)
            summary.errors.extend(live_errors)
        clock.mark("death_probe")

        console.print("[bold]eligibility[/bold]")
        # T63 — judge DEPTH. `gate.depth` above `top_n` ranks a DEEPER slate than this run will
        # deliver, so the judge sees leads the tailor never will and tier 2 drains as a queue
        # (a lead judged `eligible` today ranks in tier 1 tomorrow — `top_cmd._rank_tier` reads
        # gate verdicts, and `run_gate_stage` never re-judges a row it already decided). The
        # extra leads are cut back to `top_n` after the gate, below, and nothing past that point
        # ever sees them. `depth <= top_n` — and `depth` with the gate disarmed — ranks exactly
        # `top_n`, which is byte-identical to the behaviour that shipped.
        rank_limit = (
            settings.gate.depth
            if settings.gate.enabled and settings.gate.depth > top_n
            else top_n
        )
        # The adaptive slate: a ceiling above `top_n` ranks at least that deep, or there would be
        # no decided-good leads past `top_n` for the cut below to keep. At 0 — the default — or at
        # or below `top_n` this is a no-op.
        rank_limit = max(rank_limit, settings.slate_ceiling)
        try:
            ranked = rank_open_postings(
                engine,
                settings,
                limit=rank_limit,
                output_console=console,
                progress_console=console,
                run_id=run_id,
                # The pipeline records its own dispositions AFTER the tailor loop
                # (`_record_shortlist_dispositions`). Letting the ranker write `seen` here put the
                # suppression on the wrong side of the render: a missing `tectonic`, an invalid
                # persona or a Ctrl-C between ranking and tailoring left the whole shortlist
                # suppressed for the TTL with nothing built, and the retry re-ranked into an empty
                # shortlist. Deciding after the loop is what makes the comment below true.
                record_surfaced=False,
                # T164: the refresh above may already have fired; this keeps `run_preflight`'s
                # "taxonomy changed" line truthful, and `run_preflight` still re-checks it.
                profile_already_refreshed=profile_taxonomy_refreshed,
                first_seen_since=first_seen_since,
            )
        except NoProfileError:
            # Not a crash: a fresh install has no profile yet. The run is real and produced
            # nothing, which is exactly what the funnel should record — but it IS fatal,
            # because nothing downstream can run.
            summary.fatal = "no profile configured; nothing ranked or tailored"
            stage_errors.append(f"eligibility: {summary.fatal}")
            summary.errors.append(f"eligibility: {summary.fatal}")
            return summary
        except ProfileRowInvalid as exc:
            # A stored profile column holds a document nothing can read. FATAL, and
            # deliberately not the same shape as an absent profile: an empty `Policy`
            # materialises the catalog defaults, where only work_auth is a `blocker` and
            # the other five families fall back to `preference` — a severity that can never
            # yield `ineligible` (D-P2-1). Continuing would clear postings the user's own
            # policy rejects and report the run as successful. Systemic input outage ⇒
            # fatal. Returning here also means no evaluation and no disposition is written
            # under an identity computed from a policy nobody can read.
            summary.fatal = f"profile row unusable: {exc}"
            stage_errors.append(f"eligibility: {summary.fatal}")
            summary.errors.append(f"eligibility: {summary.fatal}")
            return summary
        summary.tenant_ranker = ranked.tenant_assumptions
        summary.direct_share_tally = ranked.direct_share
        summary.direct_routes = ranked.direct_routes
        summary.shortlist = ShortlistCounts(
            considered=ranked.considered,
            shortlisted=len(ranked.visible),
            hidden_hard_filter=ranked.hidden_hard_filter,
            hidden_non_swe=ranked.hidden_non_swe,
            hidden_zero_signal=ranked.hidden_zero_signal,
            signal_unmeasured=ranked.signal_unmeasured,
            role_unmeasured=ranked.role_unmeasured,
            hidden_ineligible=ranked.hidden_ineligible,
            hidden_below_cutoff=ranked.hidden_below_cutoff,
            skipped_not_new=ranked.skipped_not_new,
            hidden_duplicate=ranked.hidden_duplicate,
            hidden_slate_cap=ranked.hidden_slate_cap,
            slate_cap_standing=ranked.hidden_slate_cap_standing,
            hidden_cluster_cap=ranked.hidden_cluster_cap,
            hidden_lane_copy=ranked.hidden_lane_copy,
            hidden_requisition_twin=ranked.hidden_requisition_twin,
            hidden_application_limit=ranked.hidden_application_limit,
            hidden_shared_ad=ranked.hidden_shared_ad,
            hidden_dormant_board=ranked.hidden_dormant_board,
            hidden_handled=ranked.hidden_handled,
            hidden_applied=ranked.hidden_applied,
            hidden_over_seniority=ranked.hidden_over_seniority,
            uncertain_band=ranked.uncertain_band,
            band_tokens_seen_while_inert=ranked.band_tokens_seen_while_inert,
            judged_this_run=len(ranked.judged_this_run_ids),
            handled_this_run=ranked.hidden_handled_this_run,
            applied_this_run=ranked.hidden_applied_this_run,
            duplicate_this_run=ranked.hidden_duplicate_this_run,
            # `dead_this_run` is not knowable yet — liveness runs after this point — and is
            # filled in below once it is, via `dataclasses.replace` (ShortlistCounts is frozen).
        )

        # P6 slice 2 §3.4: project this run's duplicate groups onto canonical jobs, so a lead
        # built below lands on the job that covers its duplicates from the next run onward.
        # Reuses the suppressions the ranker already resolved rather than re-deduplicating the
        # corpus — the coverage that costs is two duplicates that are BOTH ineligible, which are
        # never surfaced, so grouping them changes nothing.
        summary.regrouped, regroup_errors = _regroup(engine, ranked.suppressions)
        stage_errors.extend(regroup_errors)
        summary.errors.extend(regroup_errors)
        # T511: a run that can refill its open places asks about waiting jobs too, after the gate,
        # and a link must be known before the page is asked.
        can_refill = fresh_hours is None and liveness_prober is not None
        linked_ids = [posting.posting_id for posting in ranked.visible]
        if can_refill:
            linked_ids += [posting.posting_id for posting in ranked.below_cutoff_cleared]
        # D-690: after the slate is chosen and before the route each lead is delivered with is
        # computed, so a link already on disk reaches this run's queue.
        link_errors, disk_links = _record_on_disk_links(
            engine,
            settings,
            linked_ids,
            prober=liveness_prober,
            fetcher=seed_fetcher,
            skip_scan=skip_scan,
            console=console,
        )
        stage_errors.extend(link_errors)
        summary.errors.extend(link_errors)
        # D-689: after the ranker chose the slate and before admission reads each lead's link
        # evidence, so a lane lead whose employer posting is already delivered or applied to is
        # withheld by the requisition hold this run, and the rest are delivered with the link.
        twin_errors, twin_links = _link_local_twins(engine, linked_ids, console)
        summary.relinked_urls = {**disk_links, **twin_links}
        stage_errors.extend(twin_errors)
        summary.errors.extend(twin_errors)
        clock.mark("eligibility")

        # P6 item 6 — liveness, immediately before the render and after everything that decides
        # WHICH postings are leads. Here because the gate clause is "0 dead postings reaching the
        # lead list", and this is the last point at which a posting is still only a candidate.
        #
        # A `dead` result withholds the lead from THIS run and from the ledger write below. It
        # does not close the posting: one 404 must not be able to retire a live requisition.
        # Tomorrow's run asks again, and `strike_from_shortlist` below counts the answer toward
        # the sweep's two-strike close (D-665).
        leads = list(ranked.visible)
        # T72 — the ranker's own 1-based rank, captured HERE and not inside the gate stage.
        # `leads` is filtered by the liveness sweep below and cut to `top_n` above the lane
        # split, so any index taken later is short of the true rank by however many leads
        # ranked above it were dropped. Persisted with each judge verdict so conversion can
        # be read BY RANK BAND, which is what tuning `gate.depth` needs and what no table
        # carried before (D-493 addendum).
        shortlist_ranks = {
            posting.posting_id: rank for rank, posting in enumerate(ranked.visible, start=1)
        }
        dead_job_ids: set[int] = set()
        live_text_job_ids: set[int] = set()
        indeed_requests_made = 0

        def counted_indeed(keys: Sequence[str]) -> Mapping[str, bool | None]:
            nonlocal indeed_requests_made
            assert indeed_prober is not None
            indeed_requests_made += 1
            return indeed_prober(keys)

        def check_batch(
            batch: Sequence[RankedPosting],
            prober: LivenessProber,
            *,
            ads_as_pages: bool = True,
            unknown_note: str = "unknown is served",
        ) -> tuple[dict[int, Liveness], set[int]]:
            """Ask about one batch and record what the answers say: (answers, ids the live text
            rejected). The counters accumulate, because a refill asks again (T511)."""
            results = check_leads(
                engine,
                [p.posting_id for p in batch],
                prober=prober,
                # A daytime pass delivers jobs found within hours, so it does not ask.
                indeed_prober=(
                    counted_indeed if indeed_prober is not None and fresh_hours is None else None
                ),
                workers=settings.scan_workers,
                console=console,
                # The night's allowance is one for the run, not one for each batch (T511).
                indeed_requests=INDEED_SHORTLIST_REQUESTS - indeed_requests_made,
                ads_as_pages=ads_as_pages,
            )
            link_errors, probed_links = _record_probed_links(engine, results, console)
            summary.relinked_urls.update(probed_links)
            stage_errors.extend(link_errors)
            summary.errors.extend(link_errors)
            dead_ids = {pid for pid, r in results.items() if r.withholds}
            unknown = sum(1 for r in results.values() if r.verdict == "unknown")
            redirected = sum(1 for r in results.values() if r.gone_but_redirected)
            summary.liveness_checked = (summary.liveness_checked or 0) + len(results)
            summary.liveness_dead = (summary.liveness_dead or 0) + len(dead_ids)
            summary.liveness_unknown = (summary.liveness_unknown or 0) + unknown
            summary.liveness_gone_after_redirect = (
                summary.liveness_gone_after_redirect or 0
            ) + redirected
            # The sweep's arm, for the same reason: budget 0 means this operator closes nothing
            # by probe. Caught like the sweep: a fault here costs the strikes and nothing else.
            if settings.death_probe_budget > 0 and results:
                try:
                    strikes = strike_from_shortlist(
                        engine,
                        results,
                        run_id=run_id,
                        ttl_hours=settings.death_probe_ttl_hours,
                    )
                except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                    message = f"liveness: strikes failed ({type(exc).__name__}: {exc})"
                    stage_errors.append(message)
                    summary.errors.append(message)
                else:
                    summary.liveness_struck = (summary.liveness_struck or 0) + strikes.struck
                    summary.liveness_closed = (summary.liveness_closed or 0) + strikes.closed
                    summary.liveness_strikes_cleared = (
                        summary.liveness_strikes_cleared or 0
                    ) + strikes.cleared
                    console.print(
                        f"liveness strikes: {strikes.struck} struck, {strikes.closed} closed, "
                        f"{strikes.cleared} cleared"
                    )
            live_errors, rewritten = _reject_by_live_text(
                engine,
                settings,
                {pid: r.ad_html for pid, r in results.items() if r.ad_html is not None},
                console,
            )
            stage_errors.extend(live_errors)
            summary.errors.extend(live_errors)
            if rewritten:
                summary.live_text_rejected_ids = sorted(
                    rewritten.union(summary.live_text_rejected_ids)
                )
                # Presented to nobody, so no `seen` row, as for a dead lead below.
                with engine.connect() as anchor_conn:
                    live_text_job_ids.update(job_anchors(anchor_conn, sorted(rewritten)).values())
            if dead_ids:
                summary.dead_lead_ids.extend(sorted(dead_ids))
                for posting_id in sorted(dead_ids):
                    detail = results[posting_id].detail
                    summary.errors.append(
                        f"liveness: posting {posting_id} withheld as gone ({detail})"
                    )
                # The `seen` write below must not name a job whose lead was withheld: nothing was
                # presented to anybody, so suppressing it for the TTL would hide a posting that
                # may simply have been behind a broken CDN. Same reasoning as the stage gate.
                with engine.connect() as anchor_conn:
                    dead_job_ids.update(job_anchors(anchor_conn, sorted(dead_ids)).values())
            redirected_note = (
                f", {redirected} of them gone-after-redirect" if redirected else ""
            )
            console.print(
                f"liveness: {len(results)} checked, {len(dead_ids)} gone, "
                f"{unknown} unknown ({unknown_note}){redirected_note}"
            )
            return results, rewritten

        if liveness_prober is not None:
            results, rewritten = check_batch(leads, liveness_prober)
            leads = [
                p for p in leads
                if p.posting_id not in rewritten and not results[p.posting_id].withholds
            ]

        clock.mark("liveness")

        # T42 — the headless final-eligibility-gate judge stage. HERE: after liveness (so a
        # dead lead is never sent for judging, and under T63 that is the whole DEPTH slate —
        # the extra probes are what buy the guarantee that judge seat time is never spent on a
        # posting that has already 404'd) and BEFORE T43's lane split below, so it judges the
        # WHOLE slate — both the apply and review lanes — which is what the
        # ticket asks for. `gate.enabled` defaults False; every seam below fails open (D-074)
        # rather than ever dropping a real job, and is counted rather than silently swallowed.
        # T565: one wait budget for every judge call of this run. A daytime pass never waits.
        judge_wait = LimitWait(0 if fresh_hours is not None else settings.gate.limit_wait_s)
        if settings.gate.enabled:
            console.print("[bold]gate[/bold]")
            # T366: train on the readings written before this run, ahead of every judge call, and
            # note the slate in the order the gate will see it. Shadow only: `leads` is not
            # touched, and `start` and `observe_slate` never raise.
            value_shadow = ValueShadow(settings, run_id)
            value_shadow.start(engine)
            value_shadow.observe_slate([lead.posting_id for lead in leads])
        leads, gate_result = run_gate_stage(
            engine, settings, leads, run_id=run_id, shortlist_ranks=shortlist_ranks,
            console=console, wait=judge_wait,
        )
        if value_shadow is not None:
            value_shadow.sent_slate(gate_result.sent_ids)
        # T511 — FILL THE SLATE. Copies found after the cutoff, dead links and the judge all take
        # places from the ranked list, while jobs a judge has already cleared wait below the cutoff.
        # Ask about those, in rank order, until the places are full. No judge call: each already
        # carries a current reading. A surplus is left to the cut below, so it waits.
        refill: dict[str, int] | None = None
        refilled = 0
        if fresh_hours is None and liveness_prober is not None:
            open_places = max(
                0, max(top_n, settings.slate_ceiling) - sum(p.tier <= 1 for p in leads)
            )
            queue = ranked.below_cutoff_cleared
            settled: list[RankedPosting] = []
            fills: list[RankedPosting] = []
            asked = gone = unanswered = 0
            while len(fills) < open_places and asked < len(queue):
                batch = queue[asked : asked + (open_places - len(fills)) * _REFILL_ASKS_PER_PLACE]
                try:
                    results, rewritten = check_batch(
                        batch, liveness_prober, ads_as_pages=False, unknown_note="unknown waits"
                    )
                    for posting in batch:
                        answer = results[posting.posting_id]
                        # `unknown` takes no place. A new job gets the benefit of the doubt, but
                        # an old one has a 70% chance of being gone, so it stays waiting,
                        # unrecorded, and is asked again another night.
                        if answer.verdict == "unknown":
                            unanswered += 1
                            continue
                        settled.append(posting)
                        if answer.withholds:
                            gone += 1
                        elif posting.posting_id not in rewritten:
                            fills.append(posting)
                except Exception as exc:  # noqa: BLE001 - costs the rest of the refill only
                    # The ranked slate is already checked and judged, so it is still delivered;
                    # this batch and the jobs behind it keep waiting.
                    note = (
                        f"refill: stopped after {asked} of {len(queue)} waiting job(s) asked "
                        f"({type(exc).__name__}: {exc})"
                    )
                    console.print(f"  ! {note}", markup=False)
                    stage_errors.append(note)
                    summary.errors.append(note)
                    break
                asked += len(batch)
            refilled = len(fills)
            if settled:
                with engine.connect() as anchor_conn:
                    anchors = job_anchors(anchor_conn, [p.posting_id for p in fills])
                ranked = readmit(
                    ranked, settled,
                    [anchors[p.posting_id] for p in fills if p.posting_id in anchors],
                )
                assert summary.shortlist is not None
                summary.shortlist = replace(
                    summary.shortlist,
                    shortlisted=summary.shortlist.shortlisted + len(settled),
                    hidden_below_cutoff=summary.shortlist.hidden_below_cutoff - len(settled),
                )
            for rank, posting in enumerate(fills, start=len(shortlist_ranks) + 1):
                shortlist_ranks[posting.posting_id] = rank
            # At the end, which keeps ranker order: a job waits only when every ranked lead is
            # tier 0-1, as it is.
            leads = [*leads, *fills]
            refill = {
                "open_places": open_places, "asked": asked, "taken": refilled,
                "gone": gone, "unknown": unanswered,
            }
            console.print(
                f"refill: {open_places} place(s) open, {asked} waiting job(s) asked, "
                f"{refilled} taken, {gone} gone, {unanswered} unknown"
            )
        # T63 — THE CUT, and it is the last line at which `leads` is the depth slate. Everything
        # below sees only the delivered slate: the lane split, projection, the tailor loop, the
        # cohort guard and the `seen` write. Taken off the post-gate survivors, so a lead the
        # judge rejected or liveness withheld gives its slot back to the next lead down rather
        # than shrinking the day's delivery. With `gate.seniority_hold` on, the slots go to
        # eligible in-band survivors first, then eligible ones with no seniority reading, then
        # the rest, ranker order deciding inside each group (T368, `rank/slate_order.py`): an
        # above-band lead, or one whose title the role gate could not read (T425), would only reach
        # `_review`. The delivered leads keep ranker order.
        #
        # A cut lead gets NO `seen` row (see the disposition call at the end of this function):
        # it was never presented to anybody, and a `seen` row would bury it for the whole TTL —
        # D-103's "capped postings are buried, not queued". It ranks again next run, carrying
        # the verdict this run bought for it.
        #
        # With `slate_ceiling` above `top_n` the slate is not a constant: every tier 0-1 survivor
        # is kept up to the ceiling, and undecided leads fill up to `top_n` (`_slate_size`).
        slate_size = _slate_size(leads, top_n=top_n, ceiling=settings.slate_ceiling)
        survivors = leads
        # A refill can pass the places even where the rank depth is `top_n` (T511).
        may_cut = rank_limit > top_n or refilled > 0
        if may_cut and settings.gate.seniority_hold and len(leads) > slate_size:
            survivor_ids = [posting.posting_id for posting in survivors]
            decisions, seniority, _ = gate_readings(engine, settings, survivor_ids)
            # An unread new-grad title carries no role here, so the judge alone groups it (T473).
            roles = {p.posting_id: p.role for p in survivors if not p.unread_entry}
            ages = {p.posting_id: p.age for p in survivors}
            kept = seniority_first_cut(survivor_ids, decisions, seniority, roles, slate_size, ages)
            leads = [posting for posting in survivors if posting.posting_id in kept]
            beyond_slate = [posting for posting in survivors if posting.posting_id not in kept]
            waiting = [
                p for p in survivor_ids if p not in kept
                and cut_group(decisions.get(p), seniority.get(p), roles.get(p)) == IN_BAND
            ]
        else:
            beyond_slate = leads[slate_size:] if may_cut else []
            if beyond_slate:
                leads = leads[:slate_size]
            waiting = [p.posting_id for p in beyond_slate if p.judged == IN_BAND]
        summary.waiting_ids = [*waiting, *(p.posting_id for p in ranked.below_cutoff_cleared)]
        beyond_slate_ids = frozenset(posting.posting_id for posting in beyond_slate)
        # T368: every post-gate survivor as the cut saw it, so the cut's order can be replayed.
        # Recorded only; `survivors` is the list the cut sliced, which it never mutates.
        if settings.gate.enabled:
            slate_cut = SlateCutRecord(run_id)
            slate_cut.capture(
                engine, settings, survivors, shortlist_ranks=shortlist_ranks,
                sent_ids=gate_result.sent_ids, beyond_slate_ids=beyond_slate_ids,
                top_n=top_n, slate_size=slate_size, scan_ran=not skip_scan, refill=refill,
            )
        summary.gate_beyond_slate = len(beyond_slate)
        summary.beyond_slate_ids = sorted(beyond_slate_ids)
        beyond_slate_job_ids: set[int] = set()
        if beyond_slate_ids:
            with engine.connect() as anchor_conn:
                beyond_slate_job_ids = set(
                    job_anchors(anchor_conn, sorted(beyond_slate_ids)).values()
                )
        if beyond_slate and summary.shortlist is not None:
            # The funnel's shortlist stage is defined on the DELIVERED slate, not on the ranker's
            # `visible` (T63): `advanced` feeds the tailor stage's `entered`, and a lead that was
            # cut never entered the tailor loop and is not one of its named drops, so leaving it
            # in `advanced` would leave the run unreconciled. It moves into `capped_by_top_n`,
            # which is exactly what it is — it cleared every filter and was beaten only by rank.
            # An equal amount leaves `advanced` and enters a drop, so the stage's identity keeps
            # failing on a real ranker bug; it is only the split that moves.
            summary.shortlist = replace(
                summary.shortlist,
                shortlisted=summary.shortlist.shortlisted - len(beyond_slate),
                hidden_below_cutoff=summary.shortlist.hidden_below_cutoff + len(beyond_slate),
                beyond_slate=len(beyond_slate),
            )
        if gate_result.judged or gate_result.failed_open_batches:
            beyond_note = (
                f", {summary.gate_beyond_slate} beyond the delivered slate"
                if summary.gate_beyond_slate
                else ""
            )
            console.print(
                f"gate: {gate_result.judged} judged ({gate_result.eligible} eligible, "
                f"{gate_result.ineligible} ineligible, {gate_result.uncertain} uncertain), "
                f"{gate_result.failed_open_batches} batch(es) failed open{beyond_note}"
            )
        _reduce_gate_stage(summary, gate_result, stage_errors, console)
        # T113 — the standing-queue refresh. A built lead is never on the slate again, so the
        # stage above cannot reach it; after a re-key every standing reading is stranded and 0-B's
        # promotions fall back into review until something re-judges them (D-547). HERE, after
        # the slate is judged (a lead the slate just judged is current and not re-sent) and
        # before the finalize block's `_sync_queue`, which files each folder by the readings this
        # writes. Charged to the gate stage's clock, since it is that stage's judge spending.
        #
        # Guarded as the queue sync is: it repairs COPIES of past deliveries, so a fault here must
        # cost the refresh and nothing else. Unguarded, anything it raised would reach the outer
        # handler BEFORE the tailor loop and turn one bad standing row into a fatal, empty day.
        if fresh_hours is None and settings.gate.enabled and settings.gate.refresh_budget:
            try:
                with engine.connect() as refresh_conn:
                    # T540: the by-hand leads too. `standing_queue_rows` withholds them, so a
                    # lead moved there before it was judged stayed unjudged for good.
                    standing = _refresh_order(
                        [*standing_queue_rows(refresh_conn), *manual_queue_rows(refresh_conn)]
                    )
                refresh = run_gate_refresh(
                    engine, settings, standing, run_id=run_id, console=console, wait=judge_wait,
                    observe=value_shadow.observe_refresh if value_shadow else None,
                    observe_sent=value_shadow.sent_refresh if value_shadow else None,
                )
                summary.gate_refresh_candidates = refresh.candidates
                summary.gate_refresh_sent = refresh.sent
                summary.gate_refresh_pending_after = refresh.pending_after
                refresh_errors = refresh.errors
                console.print(
                    f"gate refresh: {refresh.candidates} standing lead(s) stale, "
                    f"{refresh.sent} sent, {refresh.withheld} withheld (not the employer's "
                    f"text, or too short to judge), {refresh.pending_after} still stale"
                )
            except Exception as exc:  # noqa: BLE001 - the refresh must never cost the slate
                # UNMEASURED, not zero: batches before the fault may already have committed, and
                # a 0 here would tell the funnel the backlog was empty.
                summary.gate_refresh_candidates = None
                summary.gate_refresh_sent = None
                summary.gate_refresh_pending_after = None
                refresh_errors = (f"gate refresh: not run: {exc}",)
            for note in refresh_errors:
                console.print(f"  ! {note}", markup=False)
                stage_errors.append(note)
                summary.errors.append(note)
        clock.mark("gate")

        # T43 — the lane split moves BEFORE the tailor loop, so the render is spent on
        # apply-lane leads only. Computed once over the whole slate rather than per-lead inside
        # the loop, for the same reason `dead_job_ids` above is: one query beats N. Runs on the
        # POST-gate `leads`: a lead the gate just excluded must not be lane-classified at all.
        with engine.connect() as admission_conn:
            admitted_jobs = job_anchors(admission_conn, [p.posting_id for p in leads])
        admitted: dict[int, tuple[object, ...] | None] = {}
        for lead in leads:
            try:
                admitted[lead.posting_id] = _execution_inputs(engine, settings, lead)
            except Exception as exc:  # unavailable inputs never authorize work
                console.print(f"execution admission unavailable: posting {lead.posting_id}: {exc}")
                admitted[lead.posting_id] = None

        def still_admitted(lead: RankedPosting, *, projected: bool = False) -> bool:
            try:
                current = _execution_inputs(engine, settings, lead)
                if current is not None and current == admitted.get(lead.posting_id):
                    return True
            except Exception as exc:  # retry through normal admission on a later run
                console.print(f"execution read unavailable: posting {lead.posting_id}: {exc}")
            defer_execution(lead, projected=projected)
            return False

        def defer_execution(lead: RankedPosting, *, projected: bool = False) -> None:
            summary.execution_deferred_ids.append(lead.posting_id)
            summary.execution_deferred_after_projection += int(projected)
            console.print(
                f"execution deferred: posting {lead.posting_id}: inputs changed or unavailable"
            )

        lane_of, summary.gate_readings_absent, summary.tenant_review = _lead_lanes(
            engine, settings, leads
        )
        if slate_cut is not None:
            slate_cut.set_lanes(lane_of)

        # Names the résumé source in the log, so a projected run is distinguishable from an
        # authored one after the fact. Byte-identical to the plain header when `--project` was not
        # passed; `projection_ctx` itself stays in scope for the loop below.
        console.print(f"[bold]tailor[/bold]{' (projected)' if projection_ctx is not None else ''}")
        render_total = sum(
            lane_of.get(p.posting_id, ("", None))[0] != REVIEW_DIR for p in leads
        )
        review_total = len(leads) - render_total
        console.print(
            f"tailor: {len(leads)} leads · {render_total} renderable · {review_total} review-only",
            markup=False,
        )
        tailor_progress = StageProgress("tailor", render_total, console=console)
        review_progress = (
            StageProgress("review delivery", review_total, console=console)
            if review_total else None
        )
        # Enumerated so a run-scoped projection failure can name the leads it aborted on — this one
        # and every one behind it — rather than leaving them counted nowhere while the funnel stage
        # still claims it entered at the full shortlist. See `_abandon_unattempted`.
        for lead_index, posting in enumerate(leads):
            posting_lane, posting_version_id = lane_of.get(posting.posting_id, ("", None))
            if not still_admitted(posting):
                progress = review_progress if posting_lane == REVIEW_DIR else tailor_progress
                assert progress is not None
                progress.advance(item=posting.company)
                continue
            dest = day_dir / _slug(posting.company, posting.posting_id)
            if posting_lane == REVIEW_DIR:
                # T43. Never reaches projection or `run_tailor` — both render, and the render is
                # exactly the cost this ticket exists to stop spending on a lead the owner has to
                # read before applying anyway. `_deliver_pending_review_lead` still writes a
                # `resume_tailored` artifact row (so the delivery queue's `artifacts`-rooted JOIN
                # finds this lead at all — `delivery_queries._delivered_select` starts FROM
                # `artifacts`) and still creates `dest` with a real `.tex` stub inside it (so
                # `boardwatch verify`'s filesystem check, which stats the `.tex` path from the row,
                # does not read a missing-file discrepancy for a lead that was never meant to
                # render one).
                summary.tailored.append(
                    _deliver_pending_review_lead(
                        engine,
                        posting,
                        dest=dest,
                        posting_version_id=posting_version_id,
                        run_id=run_id,
                    )
                )
                assert review_progress is not None
                review_progress.advance(item=posting.company)
                continue
            # The authored résumé and no lineage, unless this lead is projected below. Never a
            # FALLBACK: a projection that fails does not reach `run_tailor` at all (it `continue`s),
            # because a fallback SUCCEEDS and every lead it produced would earn a permanent `built`
            # for an artifact nobody asked for — the defect the whole design exists to avoid.
            lead_resume_path = resume_path
            lead_lineage: ResumeSourceLineage | None = None
            if projection_ctx is not None:
                try:
                    # `dest` is NOT pre-created. `_publish` stages both sidecars in a sibling
                    # directory and renames them in only once every byte exists, so a lead that
                    # refuses leaves no directory at all — which `_remove_if_empty` (an `rmdir`)
                    # could not undo once one sidecar was inside it.
                    projected = project_for_posting(
                        projection_ctx,
                        engine,
                        settings,
                        posting.posting_id,
                        out_dir=dest,
                        compile_runner=default_compile_runner(),
                    )
                except OwnerHoldError:
                    defer_execution(posting)
                    tailor_progress.advance(item=posting.company)
                    continue
                except Exception as exc:
                    # Broad, then routed by SCOPE — see `_projection_scope`, which raises rather
                    # than bucketing anything the two closed catalogs do not name.
                    scope = _projection_scope(exc)
                    if isinstance(scope, ProjectionAvailability):
                        # Run-invariant: every remaining lead would fail identically, so the stage
                        # stops here exactly as it does for a missing render tool. Recorded as the
                        # RUN's verdict and as `fatal`, never as a lead outcome — counting it
                        # per-lead would grant the leads after it a disposition under a run-wide
                        # fault, which is the one mistake a total table cannot prevent by itself.
                        summary.projection_availability = scope
                        summary.fatal = _projection_unavailable(
                            scope, f"posting {posting.posting_id}: {exc}"
                        )
                        message = f"projection: {summary.fatal}"
                        stage_errors.append(message)
                        summary.errors.append(message)
                        # This lead and every one behind it get a terminal accounting before the
                        # break. Without it the stage stops with the funnel still declaring it
                        # entered at the ranker's shortlist while `advanced` and the drops hold
                        # only the work that finished first — a stage that DOES NOT RECONCILE, and
                        # a fourth case outside the three §4.5 promises are exhaustive.
                        _abandon_unattempted(summary, leads[lead_index:])
                        tailor_progress.advance(item=posting.company)
                        break
                    # Per-lead: counted, reported as a NON-fatal error, and the run continues.
                    summary.projection_outcomes[scope] += 1
                    summary.projection_failed_ids.append(posting.posting_id)
                    # A lead outcome is only ever returned by `classify_lead_outcome`, which
                    # `_projection_scope` calls behind its own `isinstance` check — so `exc` here is
                    # always a `ProjectionError` and its violation can be read as data.
                    assert isinstance(exc, ProjectionError)
                    # The violation's own fields, not `str(exc)`: that already LEADS with the issue
                    # value, so prefixing it with the outcome printed
                    # `output_io_failure: output_io_failure: …` for every member whose outcome and
                    # issue happen to share a name. The outcome is the bucket this run counted, and
                    # the violation's message names the issue in prose, so nothing is lost.
                    message = (
                        f"projection: posting {posting.posting_id}: {scope.value}: "
                        f"{exc.violation.message} ({exc.violation.where})"
                    )
                    stage_errors.append(message)
                    summary.errors.append(message)
                    tailor_progress.advance(item=posting.company)
                    continue
                summary.projection_outcomes[ProjectionLeadOutcome.PROJECTED] += 1
                lead_resume_path = projected.resume_path
                lead_lineage = projected.lineage
            if not still_admitted(posting, projected=projection_ctx is not None):
                tailor_progress.advance(item=posting.company)
                continue
            try:
                result = run_tailor(
                    engine,
                    settings,
                    posting.posting_id,
                    resume_path=lead_resume_path,
                    out_dir=_ensure_dir(dest),
                    run_id=run_id,
                    # None on the authored path, so that path is byte-identical to before. On the
                    # projected one this is what arms `_master_from_lineage`: without it the
                    # hash/version validation and the artifact's `projection_*` provenance are
                    # unreachable code.
                    source_lineage=lead_lineage,
                )
            except OwnerHoldError:
                defer_execution(posting, projected=projection_ctx is not None)
                tailor_progress.advance(item=posting.company)
                continue
            except (RenderToolMissingError, TemplateArtifactError) as exc:
                # An environment/authoring fault, not a per-lead failure (P1a): either the
                # compiler binary is missing from PATH or the template itself is broken, so
                # every remaining lead would fail identically — abort the stage rather than
                # burn through the whole shortlist re-discovering that.
                # Two different faults share this abort, and the text must say which one a user
                # has: a missing `tectonic`/`pdfinfo` is fixed on the machine, a refused
                # template is fixed in the config directory. One assignment, because
                # RUN_CONTRACT.md's table has one row per place `summary.fatal` is set.
                summary.fatal = (
                    f"render tool unavailable: {exc}"
                    if isinstance(exc, RenderToolMissingError)
                    else f"résumé template refused: {exc} — create or fix `resume_template.tex` "
                    "in your config directory, then run again"
                )
                message = f"tailor: {summary.fatal}"
                stage_errors.append(message)
                summary.errors.append(message)
                # THIS lead is not in the remainder: on a projected run it was already counted
                # `PROJECTED` — projection finished for it and the TAILOR stage is where it drops.
                # The leads behind it never reached projection at all. Same reasoning at the two
                # `break`s below; the tailor stage's own behaviour on a fatal abort is unchanged
                # from the authored path and is not this stage's balance to close.
                _abandon_unattempted_if_projected(summary, projection_ctx, leads[lead_index + 1:])
                tailor_progress.advance(item=posting.company)
                break
            except ResumeLoadError as exc:
                # A malformed or genuinely-broken master résumé (P4 item 5b: a bad contact
                # block, a leftover template artifact) is an authoring fault, not a per-lead
                # one — `load_resume()` re-validates it on every call, so every remaining lead
                # would fail identically. Abort the stage rather than rediscovering that lead
                # by lead, exactly like `RenderToolMissingError` above.
                summary.fatal = f"master résumé invalid: {exc}"
                message = f"tailor: {summary.fatal}"
                stage_errors.append(message)
                summary.errors.append(message)
                _abandon_unattempted_if_projected(summary, projection_ctx, leads[lead_index + 1:])
                tailor_progress.advance(item=posting.company)
                break
            except PersonaError as exc:
                # A malformed persona registry (bundled or {config_dir} override) is a
                # configuration fault, not a per-lead one — `load_personas()` re-validates it on
                # every call, so every remaining lead would fail identically. Fail the run
                # loudly rather than silently degrading each lead, exactly like the two above.
                summary.fatal = f"persona registry invalid: {exc}"
                message = f"tailor: {summary.fatal}"
                stage_errors.append(message)
                summary.errors.append(message)
                _abandon_unattempted_if_projected(summary, projection_ctx, leads[lead_index + 1:])
                tailor_progress.advance(item=posting.company)
                break
            except LeadArtifactError as exc:
                # Leave no empty folder behind: counting the deliverable by listing the dated
                # directory is the obvious independent check, and a husk would inflate it.
                _remove_if_empty(dest)
                summary.tailor_failed += 1
                summary.tailor_failed_ids.append(posting.posting_id)
                # A permanent `skipped` only for a refusal the RÉSUMÉ earned. `is_deterministic`
                # asks the exception, which carries both gate reasons as data (CLAUDE.md forbids
                # recovering that by string-matching the message): too many pages repeats
                # identically and is worth not re-rendering, whereas a non-zero `tectonic` exit is
                # environmental and burying the lead for it would delete a real opportunity that
                # tomorrow's run would have built. The generic `except` below records nothing for
                # the same reason.
                if exc.is_deterministic:
                    summary.unshippable_ids.append(posting.posting_id)
                message = f"tailor: posting {posting.posting_id}: {exc}"
                stage_errors.append(message)
                summary.errors.append(message)
                tailor_progress.advance(item=posting.company)
                continue
            except ResumeLineageMismatch as exc:
                # An EXPLICIT arm, above the broad one, and it has to be: `run_tailor` raises this
                # when the file it was handed is not the document its lineage describes (swapped
                # bytes, a re-parsed model, or a posting version that moved between projection and
                # tailoring). Caught by the `except Exception` below it would be filed as an
                # ordinary `tailor_failed` and `ProjectionLeadOutcome.LINEAGE_MISMATCH` could never
                # be produced — a typed refusal silently degraded into a generic bucket, which
                # ships looking green.
                #
                # Not a fatal: the mismatch is about ONE posting's projected document, and the next
                # lead's own projection and validation are independent of it.
                _retract_projected(summary.projection_outcomes)
                summary.projection_outcomes[ProjectionLeadOutcome.LINEAGE_MISMATCH] += 1
                summary.projection_failed_ids.append(posting.posting_id)
                message = (
                    f"projection: posting {posting.posting_id}: "
                    f"{ProjectionLeadOutcome.LINEAGE_MISMATCH.value}: {exc}"
                )
                stage_errors.append(message)
                summary.errors.append(message)
                tailor_progress.advance(item=posting.company)
                continue
            except Exception as exc:  # one lead failing is not the run failing (P1 item 5)
                # Leave no empty folder behind: counting the deliverable by listing the dated
                # directory is the obvious independent check, and a husk would inflate it.
                _remove_if_empty(dest)
                summary.tailor_failed += 1
                summary.tailor_failed_ids.append(posting.posting_id)
                message = f"tailor: posting {posting.posting_id}: {exc}"
                stage_errors.append(message)
                summary.errors.append(message)
                tailor_progress.advance(item=posting.company)
                continue
            if result.rewrites is not None:
                summary.rewrite_rows.extend(result.rewrites)
            summary.tailored.append(
                TailoredLead(
                    posting_id=posting.posting_id,
                    company=posting.company,
                    title=posting.title,
                    out_dir=dest,
                    pdf_built=result.pdf_path is not None,
                    why=posting.why,
                    score=posting.score.total,
                    tier=posting.tier,
                    pdf_path=result.pdf_path,
                    coverage=result.coverage,
                    degraded=result.degraded,
                )
            )
            if result.degraded:
                # A shippable-but-UNTAILORED PDF is not a failed lead (pdf_built stays True), so
                # nothing above records it. Left unsurfaced, a systematic cause — every tailored
                # output running one page over the limit, a template regression — ships generic
                # résumés on every lead while the run stays green. Recorded like a tailor
                # failure: onto the `runs` row via stage_errors, onto the funnel and CLI via
                # summary.errors. Not fatal — the untailored master is a real, correct résumé.
                message = (
                    f"tailor: posting {posting.posting_id}: shipped untailored master "
                    f"(tailored gate: {result.degrade_reason})"
                )
                stage_errors.append(message)
                summary.errors.append(message)

            tailor_progress.advance(item=posting.company)

        tailor_progress.finish()
        if review_progress is not None:
            review_progress.finish()

        # Every lead the ranker produced failed to render. Not "zero was provably right" —
        # zero was produced from a non-empty shortlist, which is a broken résumé path
        # (missing resume.yaml, tectonic gone), not an honest empty day. Postings withheld as
        # gone are subtracted first: they never entered the tailor loop, so counting them as
        # render failures would report a dead board as a broken résumé path.
        shortlisted = summary.shortlist.shortlisted if summary.shortlist else 0
        # A lead the judge rejected is subtracted for the same reason a dead one is: it never
        # entered the tailor loop, so counting it as a render failure would report a working
        # judge as a broken résumé path.
        renderable = (shortlisted - len(summary.dead_lead_ids) - len(summary.gate_excluded_ids)
                      - len(summary.live_text_rejected_ids)
                      - len(summary.execution_deferred_ids))
        # A projected lead that never reached `run_tailor` is counted here and NOT subtracted from
        # `renderable`, deliberately: it was renderable, and a run that produced nothing from a
        # non-empty shortlist must stay fatal. Subtracting them would leave the zero-output guard
        # below as the only backstop, and that guard is widened by `hidden_handled`/`hidden_applied`
        # — so on any steady-state day a projection that failed on every lead would have written
        # `status=ok` with nothing delivered.
        unrendered = summary.tailor_failed + len(summary.projection_failed_ids)
        if summary.fatal is None and renderable > 0 and not summary.tailored:
            # "project or tailor", because `unrendered` sums BOTH: a projected lead that never
            # reached `run_tailor` is in the numerator, so naming only tailoring would point an
            # operator at the résumé path for a failure that happened before it.
            summary.fatal = f"every lead failed to project or tailor ({unrendered}/{renderable})"

        # P3 item 5 (B5) — zero-output guard. Reachable when `renderable == 0`, which is either a
        # candidate-less day (`shortlisted == 0`) or — since P6 item 6 — a day where a non-empty
        # shortlist was entirely WITHHELD as dead. The second is why the fatal above subtracts
        # `dead_lead_ids` and why this guard takes them: `shortlisted > 0` no longer implies the
        # fatal already fired. Checked BEFORE cohort completeness (design's stated order) so the
        # more specific empty-day message wins when both would otherwise fire on the same run.
        judged = ranked.judged_this_run_ids
        dead_this_run = len(set(summary.dead_lead_ids) & judged)
        if summary.shortlist is not None:
            # Filled in here, not at the initial population above: liveness (which produces
            # `dead_lead_ids`) runs after that point. `ShortlistCounts` is frozen.
            summary.shortlist = replace(summary.shortlist, dead_this_run=dead_this_run)
        # A bounded fresh slice may legitimately lose every candidate to normal filters.
        # Cohort and render/filesystem failures remain fatal on both paths.
        # A bounded slate explicitly withdrawn at execution is an explained empty result,
        # even when the ranker judged other candidates beyond this run's selected slate.
        slate_deferred = bool(leads) and {p.posting_id for p in leads}.issubset(
            summary.execution_deferred_ids
        )
        if (summary.fatal is None and not summary.tailored and fresh_hours is None
                and not slate_deferred):
            # T131. INTERSECTED with `judged`, because the denominator counts only postings whose
            # deterministic evaluation THIS run wrote: a lead the gate excluded on a verdict
            # computed in a prior run is not in it, and subtracting the raw count would underflow
            # and turn a false fatal into a crash. Minus `dead_lead_ids` so the two post-rank
            # fates cannot both claim one posting — disjointness built, not asserted.
            gate_rejected_this_run = len(
                (set(summary.gate_excluded_ids) & judged) - set(summary.dead_lead_ids)
            )
            summary.fatal = _zero_output_guard(
                len(judged),
                handled_this_run=ranked.hidden_handled_this_run,
                applied_this_run=ranked.hidden_applied_this_run,
                duplicate_this_run=ranked.hidden_duplicate_this_run,
                dead_this_run=dead_this_run,
                gate_rejected_this_run=gate_rejected_this_run,
                live_text_rejected_this_run=len(set(summary.live_text_rejected_ids) & judged),
            )

        # P3 item 9 — cohort completeness. Every SHORTLISTED candidate (`ranked.visible`, which
        # EXCLUDES `skipped_not_new` — top_cmd.py:63) must have reached a terminal state: a lead
        # (`summary.tailored`) or a tailor failure (`summary.tailor_failed_ids`). Reconciled by
        # posting_id SET, not by count, so a compensating bug cannot balance.
        if summary.fatal is None:
            # Postings withheld as gone are removed from the cohort rather than added to the
            # accounted set: they are a THIRD terminal state, not a lead and not a render
            # failure, and folding them into either would make one of those counts a lie. A lead
            # whose PROJECTION refused is removed for exactly that reason — a fourth terminal
            # state, and the tailor stage never ran for it. A lead the final-eligibility judge
            # persisted `ineligible` for is the FIFTH: removed from the slate before tailoring,
            # persisted as a gate row, reported under `gate_ineligible` — decided, not lost.
            # T63 adds `beyond_slate_ids`: a lead `gate.depth` had judged but this run did not
            # deliver reached no terminal state because it was never in the cohort — it is not a
            # lead, not a render failure and not a loss. Subtracted rather than accounted, for
            # the same reason the four above are. Empty unless `gate.depth > top_n`.
            visible_ids = (
                frozenset(posting.posting_id for posting in ranked.visible)
                - frozenset(summary.dead_lead_ids)
                - frozenset(summary.live_text_rejected_ids)
                - frozenset(summary.projection_failed_ids)
                - frozenset(summary.gate_excluded_ids)
                - beyond_slate_ids
                - frozenset(summary.execution_deferred_ids)
            )
            lead_ids = frozenset(lead.posting_id for lead in summary.tailored)
            failed_ids = frozenset(summary.tailor_failed_ids)
            summary.fatal = _cohort_guard(visible_ids, lead_ids, failed_ids)

        # P3 item 6 — filesystem-truth. The leads the DB says this run produced must have a
        # folder on disk. Reuses slice 4's `pipeline/freshness.py` reconciliation rather than a
        # second implementation; only the folder/artifact-row clause, not `funnel_present` or
        # `status`, since neither has been written yet at this point in the run.
        if summary.fatal is None:
            with engine.connect() as conn:
                folder_count, artifact_rows = folders_reconcile(conn, run_id)
            if folder_count != artifact_rows:
                summary.fatal = (
                    f"filesystem-truth: {folder_count} lead folder(s) on disk vs "
                    f"{artifact_rows} tailored artifact row(s) in the store for run {run_id}"
                )

        # P6 slice 2 §5.3 — the whole ledger write, AFTER the loop AND after all four late
        # fatals, so every disposition names work that actually happened: `built` only for a
        # lead whose artifact already exists, and `seen` only when the stage got far enough to
        # have presented the shortlist at all. A crash between ranking and here leaves the job
        # undisposed, which over-shows it next run. That is the safe direction; the opposite
        # would suppress a job with no deliverable.
        #
        # BELOW the late fatals, not above them, and that placement is the whole guarantee:
        # `stage_completed` gates the `seen` tier, and above this point `summary.fatal` could
        # not yet see the all-leads-unrendered fatal, the zero-output guard, the cohort guard
        # or the filesystem-truth guard. A run that ended in any of the four still banked
        # `seen` for its whole shortlist and suppressed it for the TTL — on the strength of a
        # broken résumé path, which is exactly what the tier is gated against and the same
        # reason the ranker is called with `record_surfaced=False`. Nothing between the two
        # positions reads `job_dispositions`: the two guards take values off `ranked`/`summary`
        # and `folders_reconcile` counts `artifacts` rows against folders on disk.
        # D-670: a fresh pass must not hide a lead that failed to build. The nightly run retries it.
        fresh_failed_job_ids: set[int] = set()
        if fresh_hours is not None:
            fresh_failed = {*summary.tailor_failed_ids, *summary.projection_failed_ids}
            with engine.connect() as anchor_conn:
                fresh_failed_job_ids = set(job_anchors(anchor_conn, sorted(fresh_failed)).values())
        _record_shortlist_dispositions(
            engine,
            settings,
            summary,
            run_id,
            # A job whose posting was withheld as gone is dropped from the `seen` tier for the
            # same reason a fatal drops the whole tier: it was never presented to anybody.
            # T63: and a job whose lead ranked beyond the delivered slate is dropped for the
            # same reason again. `gate.depth` judged it; nothing presented it. A `seen` row
            # would bury it for the TTL and the verdict this run paid for would go unused.
            surfaced_job_ids=tuple(
                job_id
                for job_id in ranked.surfaced_job_ids
                if job_id not in dead_job_ids
                and job_id not in live_text_job_ids
                and job_id not in beyond_slate_job_ids
                and job_id not in fresh_failed_job_ids
                and job_id not in {admitted_jobs[p] for p in summary.execution_deferred_ids
                                   if p in admitted_jobs}
            ),
            stage_completed=summary.fatal is None,
        )

        # The gate backlog: in-field postings the ranker put BELOW the judged slate, which the gate
        # stage cannot reach, so without it a good lead ranked past `depth` is never judged and
        # never climbs to tier 1. HERE, after the tailor loop and the `seen` write, because it
        # delivers nothing this run: ahead of the loop, a seat cutoff or a stalled judge would
        # spend the day's tailoring on leads nobody receives today. After the refresh, so a lead
        # the refresh just judged is current and not re-sent. Charged to the tailor stage's
        # clock. Guarded as the refresh is: a fault costs the backlog and nothing else.
        if fresh_hours is None and settings.gate.enabled and settings.gate.backlog_budget:
            try:
                backlog = run_gate_backlog(
                    engine, settings, ranked.below_cutoff_in_field, run_id=run_id, console=console,
                    wait=judge_wait,
                    first=ranked.below_cutoff_unread_entry,
                    observe=value_shadow.observe_backlog if value_shadow else None,
                    observe_sent=value_shadow.sent_backlog if value_shadow else None,
                    order=value_shadow.order_backlog if value_shadow else None,
                )
                summary.gate_backlog_candidates = backlog.candidates
                summary.gate_backlog_unjudgeable = backlog.unjudgeable
                summary.gate_backlog_sent = backlog.sent
                summary.gate_backlog_judged = backlog.judged
                summary.gate_backlog_eligible = backlog.eligible
                summary.gate_backlog_ineligible = backlog.ineligible
                summary.gate_backlog_uncertain = backlog.uncertain
                summary.gate_backlog_failed_open = backlog.failed_open_batches
                summary.gate_backlog_breaker_skipped = backlog.breaker_skipped
                backlog_errors = backlog.errors
                console.print(
                    f"gate backlog: {backlog.candidates} posting(s) unjudged "
                    f"({backlog.unjudgeable} of them unjudgeable), {backlog.sent} sent, "
                    f"{backlog.judged} judged ({backlog.eligible} eligible, "
                    f"{backlog.ineligible} ineligible, {backlog.uncertain} uncertain), "
                    f"{backlog.failed_open_batches} batch(es) failed open"
                )
            except Exception as exc:  # noqa: BLE001 - the backlog must never cost the slate
                summary.gate_backlog_candidates = None
                summary.gate_backlog_unjudgeable = None
                summary.gate_backlog_sent = None
                summary.gate_backlog_judged = None
                summary.gate_backlog_eligible = None
                summary.gate_backlog_ineligible = None
                summary.gate_backlog_uncertain = None
                summary.gate_backlog_failed_open = None
                summary.gate_backlog_breaker_skipped = None
                backlog_errors = (f"gate backlog: not run: {exc}",)
            for note in backlog_errors:
                console.print(f"  ! {note}", markup=False)
                stage_errors.append(note)
                summary.errors.append(note)
        summary.evaluated = _count_evaluations(engine, run_id)
        clock.mark("tailor")
        return summary
    except BaseException as exc:
        # #4: the finally below closes the row either way. Without recording the exception,
        # a crashed run and a clean empty run are indistinguishable in the ledger — the row
        # reads as finished with no errors. The message is in scope here; do not drop it.
        message = f"pipeline: aborted: {exc!r}"
        stage_errors.append(message)
        # ALSO onto the summary, which is what the funnel artifact reads. Recording it only in
        # stage_errors put it in the `runs` row but left the artifact reporting a crashed run as
        # RECONCILES with no FATAL line and an empty Errors section — and Gate P0 asks the
        # artifact to be answerable on its own.
        summary.errors.append(message)
        if summary.fatal is None:
            summary.fatal = message
        raise
    finally:
        if head_start is not None:
            head_start.stop()
        # After all scan-driven work, before either artifact. No scan means no evidence and
        # no watch changes; with the setting off this makes no migration probes at all.
        if scan_summary is not None and settings.follow_board_moves and scan_summary.dead_boards:
            try:
                summary.board_moves, move_errors = follow_board_moves(
                    engine, settings, scan_summary.dead_boards
                )
            except Exception as exc:  # setup failure must not prevent reports or change watches
                move_errors = [f"board moves: {exc}"]
            summary.errors.extend(move_errors)
            stage_errors.extend(move_errors)
        # `status=failed` with `errors_json=[]` is a run that cannot say why it failed, and it
        # is the shape an unattended failure actually took: the reason lived only in the
        # console log. Four fatal paths reach here without ever touching `stage_errors` — the
        # all-leads-unrendered fatal, `_zero_output_guard`, `_cohort_guard` and the
        # filesystem-truth guard all set `summary.fatal` and fall through — so this is the
        # choke point that guarantees the reason is persisted.
        #
        # HERE rather than at each of those four sites, and that is the whole point: the
        # failure mode is not those four, it is the FIFTH fatal path somebody adds later and
        # forgets to record. A guarantee that lives in one place a fatal cannot bypass is
        # retroactively correct for a path that has not been written yet; four more `append`
        # calls would only be correct for the four that exist today.
        #
        # The sites that DO record prefix the reason with their stage (`scan: `, `projection: `,
        # `tailor: `) and the crash handler records it verbatim, so on every current path the
        # reason is a SUFFIX of what was already appended. `endswith` is the dedup test rather
        # than substring containment: it is exact for all of them, and where a future site
        # wraps the reason differently it errs toward recording it TWICE rather than not at
        # all — the safe direction for a guard whose only job is that the reason is never
        # missing. `summary.errors` is left alone: the funnel already renders `summary.fatal`
        # as its own FATAL line, so the artifact could always answer this and only the row
        # could not.
        if summary.fatal is not None and not any(
            recorded.endswith(summary.fatal) for recorded in stage_errors
        ):
            stage_errors.append(f"fatal: {summary.fatal}")
        # Tied to `fatal`, not to `stage_errors`: a run that lost one lead to a tailor failure
        # is a successful run with an error, and the artifact's FATAL line is the thing a
        # reader already treats as "this run did not deliver". Keeping the two in step means
        # `status == failed` and a FATAL line in the artifact can never disagree. The crash
        # path sets `summary.fatal` before re-raising, so an abort reaches here as `failed`.
        # Guarded, and it is the FIRST link in the finally chain that made this necessary:
        # everything after it — the funnel artifact, the delivery queue, the morning digest,
        # the six soft detectors and the heartbeat — is unreachable if this raises. An
        # unguarded raise here also REPLACES the run's own outcome with a store error while
        # the exception from the try block is still propagating, so an operator would be told
        # the database was locked and never told the résumé path was broken. Reported onto
        # `summary.errors` rather than only printed, for the same reason the artifact writes
        # below are: the row cannot record it (that is what just failed), so the artifact is
        # the only place left that can. The row is then left `running` and the next run's
        # reaper closes it — the safe direction, and visible.
        #
        # Retried ONCE (T129) before it is given up on. The failure this converts is
        # contention, not corruption: `finish_run` owns its transaction, so a raise rolled the
        # whole statement back and a second attempt writes exactly what the first meant to.
        # One re-attempt and no loop — see `_finish_run_with_one_retry`. If the re-attempt
        # fails too, nothing changes about this handler — the note goes to the console and
        # `summary.errors`, never to the row, because the row is what just refused the write —
        # and `terminal_status_persisted` stays False, which withholds the heartbeat below.
        #
        # Where the ESCALATABLE alerts begin, and why a mark is needed at all: `summary.errors`
        # is not "the run's alerts". It accumulates every stage error the pipeline produced — a
        # single 404 on one board slug, a lane that could not collect, a per-lead projection or
        # tailor degradation — and those are routine on a 379-board fleet. Measured over the last
        # 25 runs, NINE carried a non-empty `summary.errors` and not one of the nine was a
        # finalize-block alert: runs 124-128 each carried `plaid: HTTP 404` for one dead slug.
        # Escalating that list would drive an external monitor DOWN on five consecutive ordinary
        # `status=ok` runs, and an owner who learns a DOWN check means nothing has lost the only
        # property this channel has. Everything appended from here on is a deliberate ALERT: the
        # artifact-write failures, the six soft detectors, and the heartbeat's own result.
        #
        # The mark sits ABOVE the `finish_run` attempt rather than below the form sweep (T129),
        # and that move costs nothing and buys the one alert that most needed the channel:
        # NOTHING between here and the funnel write below appends to `summary.errors` except
        # the terminal-persistence failure itself, a form sweep that RAISED (T134) and the résumé
        # sweep, whose per-lead failures are marked `not_escalated` — the coverage load still only
        # prints — so the slice gains those notes and no stage error.
        # Both belong in it: a run row left `running` is the most consequential thing this block
        # can report, and a sweep that asked no board anything is the second.
        escalatable_from = len(summary.errors)
        # Positions in `summary.errors` that the digest carries but the escalation does not: a
        # READING the owner looks at when at the machine, not a fault to act on while away
        # (D-695). Kept by index, never by matching the text.
        not_escalated: set[int] = set()
        try:
            _finish_run_with_one_retry(
                engine,
                run_id,
                errors=stage_errors,
                status=RUN_FAILED if summary.fatal is not None else RUN_OK,
            )
            summary.terminal_status_persisted = True
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"finish_run failed, run row left unfinished: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
        # After finish_run, so the artifact records a finished_at rather than reporting every
        # run as still in progress. Failure to write is reported and swallowed on purpose:
        # this block runs while an exception may be propagating, and raising here would
        # replace the real cause of the failure with a reporting error.
        # Loaded ONCE, before either artifact, and handed to both (D-274). `held` is a live
        # count of open postings with no run dimension, so loading it per artifact would let
        # the funnel and the morning file disagree about one run's coverage whenever a
        # posting closed in between. Its own failure costs the SECTION, not the artifact:
        # this returns None and the renderers say so, where an escaping exception would take
        # the whole funnel down with it through the except below.
        coverage_start = perf_counter()
        summary.board_coverage = _load_board_coverage(engine, run_id, console)
        summary.board_coverage_seconds = perf_counter() - coverage_start
        # Last FUNNEL mark, inside the `finally` so it fires on crash and early-return paths
        # too — those are exactly the runs whose cost breakdown is worth having. On a clean run
        # it covers `finish_run` and the coverage load above and nothing else: the late guards
        # sit BEFORE `clock.mark("tailor")` and are charged there. On an aborting run it also
        # absorbs everything since the last mark that completed, which is the point of marking
        # boundaries rather than wrapping stages.
        #
        # `finalize`, not `reports`: the three artifact writes below run AFTER this mark, and
        # they must — the funnel is one of them and cannot contain its own duration. The
        # markdown states that exclusion rather than letting the shares imply otherwise.
        clock.mark("finalize")
        summary.stage_durations = list(clock.durations)
        # T96. HOISTED OUT OF `_sync_queue`, and the ordering is the whole point. The funnel is
        # written a few lines below and the queue sync runs after it — deliberately, because the
        # queue "must not sit upstream of an artifact a gate reads" (the block comment at the
        # sync's own call site). So while the sweep lived inside `_sync_queue` its counts were
        # produced AFTER the artifact that is supposed to carry them, and the only place they
        # ever reached was a console line in a log file nobody opens. Moving `_emit_funnel` down
        # would have fixed the section and broken that rule; moving the sweep up fixes it and
        # keeps the rule.
        #
        # Behaviour-preserving for the queue, which is the thing that reads what the sweep
        # writes: `sweep_form_questions` commits each cached form on its own, so everything this
        # pass stored is durable before this connection closes, and the connection `_sync_queue`
        # opens below therefore sees exactly what it saw when the sweep ran inside it — a lead
        # whose form was fetched this run still lands in the right lane on this run rather than
        # the next one. The two connections are sequential, never concurrent, so nothing here
        # contends with the queue for the store.
        #
        # D-656: the clock continues through the tail, logging each boundary. Keep the funnel's
        # D-343 snapshot above unchanged; copy the complete durations to the summary only after
        # escalation, so no tail cost leaks into the artifact's historical timing contract.
        try:
            with engine.connect() as conn:
                summary.form_questions = _sweep_form_questions(
                    conn, settings, console, form_fetcher, summary
                ) if fresh_hours is None else None
        except Exception as exc:  # noqa: BLE001 - a mute section beats a lost funnel
            # ONLY reachable for a connection this could not open or close: the sweep itself
            # already catches its own failures and returns `None`. Guarded all the same, and
            # for the same reason `_load_board_coverage` above is: this runs inside a `finally`
            # that may already be unwinding, and everything after it — the funnel, the queue,
            # the soft detectors, the morning digest, the heartbeat — is unreachable if it
            # raises. Printed and NOT appended to `summary.errors`: this arm covers only opening
            # or closing the connection, and a failure to do that is reported by every other
            # store write in this block. A sweep that RAISES is recorded, inside
            # `_sweep_form_questions` itself.
            console.print(f"  ! application forms: not swept ({exc})", markup=False)
        if summary.form_questions is not None:
            console.print(
                f"  application forms: {summary.form_questions.candidates} greenhouse leads, "
                f"{summary.form_questions.cached} cached, "
                f"{summary.form_questions.fetched} fetched, "
                f"{summary.form_questions.unfetched} unfetched, "
                f"{summary.form_questions.budget_refused} refused by budget",
                markup=False,
            )
        clock.mark("form_sweep", console=console)
        # A lead released from review holds only a stub. HERE, after everything that moves a lane
        # (the gate passes, the form sweep) and before the funnel, which carries the counts, and
        # the queue sync, which copies the PDF. Full runs only, and never on a run that is already
        # failing.
        if fresh_hours is None and summary.fatal is None:
            sweep_failures: list[str] = []
            try:
                summary.resume_sweep, sweep_failures, sweep_fault = _render_released_leads(
                    engine,
                    settings,
                    console,
                    projection_ctx=projection_ctx,
                    resume_path=resume_path,
                    out_root=out_root,
                    day_dir=day_dir,
                    run_id=run_id,
                )
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                sweep_fault = f"not run: {exc}"
            if sweep_failures:
                # Capped as the queue's note is.
                shown = "; ".join(sweep_failures[:3])
                if len(sweep_failures) > 3:
                    shown += f"; +{len(sweep_failures) - 3} more"
                note = f"résumé sweep: {shown}"
                console.print(f"  ! {note}", markup=False)
                # Not escalated, as a fresh lead's failure is not: the sweep tries the lead again
                # every night, and one résumé that does not fit would raise the alert each time.
                not_escalated.add(len(summary.errors))
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
            if sweep_fault is not None:
                note = f"résumé sweep: {sweep_fault}"
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
            if summary.resume_sweep is not None:
                sweep = summary.resume_sweep
                console.print(
                    f"  released leads: {sweep.due} without a résumé, {sweep.rendered} rendered "
                    f"({sweep.degraded} untailored), {sweep.failed} failed, "
                    f"{sweep.over_cap} left for later, "
                    f"{sweep.pdf_missing_other} missing a PDF for another reason",
                    markup=False,
                )
        clock.mark("resume_sweep", console=console)
        try:
            summary.funnel = _emit_funnel(
                engine, settings, summary, scan_summary, day_dir, console
            )
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            # Recorded, not just printed (D-287, open question 1). Still fail-open — a
            # reporting failure must never discard a run that produced real leads — but
            # `finish_run` has already committed above, so until this write a funnel-less run
            # was byte-identical to a clean one in the store. That is the wrong thing to be
            # invisible: Gate P3 counts clean unattended runs while B1 and B5 are read out of
            # the funnel. `append_run_error` only appends; it cannot touch status or
            # finished_at, because a reporting failure is not a run outcome.
            note = f"funnel artifact not written: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        clock.mark("funnel", console=console)
        # T303: the near-miss report, computed once here because over every open posting's
        # current evaluation it costs about two minutes, far too long for a page load (owner
        # ruling 2026-11-17). Full runs only. Written beside the funnel; the web page reads the
        # newest. Non-fatal, recorded like every report failure, and above `_emit_morning`.
        if fresh_hours is None:
            try:
                with engine.connect() as conn:
                    # T315: bounded. SQLite calls the handler every N VM steps, and a non-zero
                    # return aborts the statement, so a pass far past its measured cost (98.7 s
                    # on the live store) stops instead of holding the lease and its read
                    # snapshot on. The abort lands in the handler below: a run error, no report.
                    raw = conn.connection.driver_connection
                    deadline = perf_counter() + NEAR_MISS_BUDGET_SECONDS
                    raw.set_progress_handler(  # type: ignore[union-attr]
                        lambda: 1 if perf_counter() > deadline else 0, NEAR_MISS_CHECK_STEPS
                    )
                    try:
                        near_miss = compute_near_miss_report(conn, settings)
                    finally:
                        raw.set_progress_handler(None, 0)  # type: ignore[union-attr]
                if perf_counter() > deadline:
                    # The handler sees only SQLite's own steps; Python work after the last
                    # statement could still cross the line, and a late report is not published.
                    raise TimeoutError(f"past its {NEAR_MISS_BUDGET_SECONDS:.0f} s budget")
                day_dir.mkdir(parents=True, exist_ok=True)
                target = day_dir / f"{NEAR_MISS_PREFIX}{run_id}.json"
                partial = target.with_suffix(".json.partial")
                partial.write_text(json.dumps(near_miss) + "\n", encoding="utf-8")
                partial.replace(target)  # atomic: a page never reads a half-written report
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                note = f"near-miss report not written: {exc}"
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
            clock.mark("near_miss", console=console)
        # T489: the cleared jobs still waiting for a slate place, for the page's list of older jobs.
        # Ranking the store takes minutes, so the page reads this file and asks the store only which
        # of them still stand. Full runs only: a daytime pass ranks nothing but fresh postings.
        if fresh_hours is None and summary.waiting_ids is not None:
            try:
                day_dir.mkdir(parents=True, exist_ok=True)
                target = day_dir / f"{WAITING_PREFIX}{run_id}.json"
                partial = target.with_suffix(".json.partial")
                partial.write_text(
                    json.dumps({"posting_ids": summary.waiting_ids}) + "\n", encoding="utf-8"
                )
                partial.replace(target)  # atomic: a page never reads a half-written report
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                note = f"waiting list not written: {exc}"
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
        # T366: the value model's shadow file, beside the funnel. Reporting only: a failure is
        # recorded like the near-miss report's, and this sits above `_emit_morning` like every
        # soft alert. Marked only when a shadow ran, so a run with the gate off keeps its stages.
        if value_shadow is not None:
            try:
                value_shadow.finish(engine, day_dir)
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                note = f"value shadow not written: {exc}"
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
            clock.mark("value_shadow", console=console)
        # T368: the slate cut's survivor list, recorded like the value shadow above and for the same
        # reason above `_emit_morning`. Marked only when the cut was reached with the gate on.
        if slate_cut is not None:
            try:
                slate_cut.finish(day_dir)
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                note = f"slate cut record not written: {exc}"
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
            clock.mark("slate_cut", console=console)
        # The delivery queue (design §4.3), guarded exactly as the two artifact writes are. It
        # sits BETWEEN them so a failure here reaches the morning digest below, which is the
        # file the owner actually reads. The queue holds COPIES of what the run already
        # delivered — the résumé and the funnel above are the run's real output — so a queue
        # failure must cost the queue and nothing else, and it must not sit upstream of an
        # artifact a gate reads. Recorded on `summary.errors` as well as printed, because
        # `run_cmd` prints that list after the call returns and a silently unwritten queue is a
        # queue the owner will trust anyway.
        try:
            lead_failures, folder_failures = _sync_queue(
                engine, settings, console,
                queue_root=queue_root,
            )
            queue_failures = _interleave(lead_failures, folder_failures)
            # Per-lead failures used to stop at the log line above, which is defensible while
            # somebody is watching the run and is not defensible unattended: `run_cmd` prints that
            # line into a file nobody opens, so a queue that had quietly stopped copying leads was
            # byte-identical in the store to one that copied every one of them — and the owner
            # would go on trusting a queue that had gone empty. Escalated to the same two places
            # every other reporting failure in this block reaches, and durable through
            # `append_run_error` because `finish_run` has already committed. Still NOT fatal, for
            # the reason the block comment above gives: the queue holds COPIES, and the dated tree
            # and the funnel are the run's real output.
            if queue_failures:
                # Capped rather than joined whole: a systemic queue fault fails every lead, and a
                # note carrying hundreds of details would be stored in `runs.errors_json` and
                # reprinted into the morning digest. Three name the shape; the count stays exact.
                # `_interleave` is what stops three lead failures hiding every folder failure —
                # the cap would otherwise fall entirely inside whichever kind came first.
                shown = "; ".join(queue_failures[:3])
                if len(queue_failures) > 3:
                    shown += f"; +{len(queue_failures) - 3} more"
                note = (
                    f"delivery queue: {len(queue_failures)} lead folder(s) failed to copy or "
                    f"drain — {shown}"
                )
                console.print(f"  ! {note}", markup=False)
                summary.errors.append(note)
                _record_run_error(engine, run_id, note)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"delivery queue not synced: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            # Durable, like the funnel and morning handlers: this runs after `finish_run`,
            # so `summary.errors` alone never reaches `runs.errors_json` (D-287).
            _record_run_error(engine, run_id, note)
        clock.mark("queue_sync", console=console)
        # F4 intake-death detector. The heartbeat below fires on any clean outcome, so a
        # run that scans fine but finds NOTHING new — a dead fleet, a silent fetch
        # regression — pages nobody. This reads the per-run net-new count the scan already
        # persisted (`runs.new_count`) and raises a SOFT alert when a window of scanning
        # runs all read zero. It never sets `fatal`: the run succeeded, so the heartbeat
        # must still fire — a stalled intake tickets, it does not trip the dead-man's
        # switch. Recorded on `summary.errors` (reprinted by `run_cmd`) and, because
        # `finish_run` has already committed, made durable through `append_run_error`.
        try:
            intake_alert = check_intake_death(engine) if fresh_hours is None else None
            if intake_alert is not None:
                console.print(f"  ! {intake_alert}", markup=False)
                summary.errors.append(intake_alert)
                _record_run_error(engine, run_id, intake_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"intake-death check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Partial scan-outage soft alert. `is_systemic_scan_outage` only fatals when EVERY
        # board fails; a provider or IP block can dark most of the fleet while a few boards
        # complete, which is not systemic — the heartbeat stays green and F4 cannot see it
        # because the survivors still emit net-new. Soft and non-fatal, recorded in the run.
        # `scan_summary` is None on a lane-only or `--no-scan` run.
        #
        # Guarded (T129), and the guard is about `append_run_error`, not about the detector:
        # this block had no `try` of any kind, so a store fault on the one write it makes
        # aborted the whole finalize block — `_emit_morning`, the heartbeat gate and the
        # escalation below it all skipped — and turned a soft alert into a silent run. Swallowed
        # and printed, the direction `_load_board_coverage` already takes: a mute section beats
        # a lost finalize. The three sibling blocks below carry the same guard for the same
        # reason.
        if scan_summary is not None:
            try:
                outage = scan_outage_alert(scan_summary.companies, summary.scan_boards_failed)
                if outage is not None:
                    console.print(f"  ! {outage}", markup=False)
                    summary.errors.append(outage)
                    _record_run_error(engine, run_id, outage)
            except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
                console.print(f"  ! scan-outage alert not recorded: {exc}", markup=False)
        # Degraded-scan soft alert (T130), and it is the other half of narrowing the fatal
        # predicate above: every board that returned anything returned `partial`, which the
        # predicate used to call a systemic outage and refuse. It no longer does — `partial`
        # holds real postings — so the run succeeds, the heartbeat fires, and without this the
        # owner would never learn the listings it ranked, closed and delivered against were
        # incomplete. Its sibling above cannot cover it: no board FAILED, so the ratio is zero.
        # Same guard, same reason (T129): a store fault on this one write must not cost the
        # digest. Above `_emit_morning` like every soft alert in this block.
        if scan_summary is not None:
            try:
                degraded = degraded_scan_alert(
                    scan_summary.companies,
                    scan_summary.complete,
                    scan_summary.unchanged,
                    scan_summary.partial,
                    scan_summary.head,
                )
                if degraded is not None:
                    console.print(f"  ! {degraded}", markup=False)
                    summary.errors.append(degraded)
                    _record_run_error(engine, run_id, degraded)
            except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
                console.print(f"  ! degraded-scan alert not recorded: {exc}", markup=False)
        # Mass-death soft alert (D-754). The sweep's strikes are already written; a site-wide page
        # change that struck every row of one host closes them all on the next run, so this is
        # the owner's one run to look. Same guard as its siblings, above `_emit_morning`.
        if summary.death_probe is not None and summary.death_probe.cost is not None:
            try:
                mass_death = mass_death_alert(summary.death_probe.cost)
                if mass_death is not None:
                    console.print(f"  ! {mass_death}", markup=False)
                    summary.errors.append(mass_death)
                    _record_run_error(engine, run_id, mass_death)
            except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
                console.print(f"  ! mass-death alert not recorded: {exc}", markup=False)
        # A lane that found jobs and kept none (T492). It raised nothing, so no error line exists
        # for it, and its counts reach only someone who opens the funnel: hiring.cafe did this on
        # 13 runs before anyone looked. Same guard as its siblings, above `_emit_morning`.
        try:
            for kept_none in lanes_that_kept_none(summary.lanes):
                console.print(f"  ! {kept_none}", markup=False)
                summary.errors.append(kept_none)
                _record_run_error(engine, run_id, kept_none)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"lane-kept-none check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Delivery-drought soft alert. Intake can be healthy while the tailor, rank, or delivery
        # path silently ships nothing; the heartbeat stays green and intake-death cannot see it
        # (net-new > 0). Fires only when the last clean runs each judged a candidate yet
        # delivered zero — a quiet day and an eligibility collapse both abstain. Non-fatal.
        try:
            drought = check_delivery_drought(engine) if fresh_hours is None else None
            if drought is not None:
                console.print(f"  ! {drought}", markup=False)
                summary.errors.append(drought)
                _record_run_error(engine, run_id, drought)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"delivery-drought check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Apply-lane drought soft alert, and it sits HERE, immediately below its sibling, because
        # the sibling is blind to exactly one fault: `check_delivery_drought` counts
        # `resume_tailored` artifacts, which are written whichever lane the lead routes to. So a
        # global break in location classification, the role gate or a requirement flag would send
        # every lead to `_review`, keep artifacts flowing at the normal rate, leave the drought
        # check abstaining and the heartbeat green — and ship zero apply-ready leads for a
        # fortnight. Fires only when the last clean runs each delivered PLACEABLE leads and none
        # reached the apply lane; a run that delivered nothing abstains and is the sibling's story.
        # Non-fatal: those leads are in `_review`, reviewable and not lost.
        #
        # Above `_emit_morning` like every soft alert here — below it the alert still fires, is
        # still recorded, and is invisible in the one artifact an unattended owner reads.
        try:
            lane_alert = check_apply_lane_drought(engine) if fresh_hours is None else None
            if lane_alert is not None:
                console.print(f"  ! {lane_alert}", markup=False)
                summary.errors.append(lane_alert)
                _record_run_error(engine, run_id, lane_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"apply-lane-drought check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # B8's volume half, and it sits HERE for the same reason the drought check sits below
        # `check_delivery_drought`: the sibling above cannot see this fault. That one fires only
        # when NO lead reaches the apply lane across a window, so a run that placed 19 against
        # B8's bar of 20 is invisible to it — nineteen arrivals are nineteen reasons for it to
        # stay quiet. Reads the cohort the funnel already published rather than counting again,
        # so the alert and the artifact can never disagree; abstains when the funnel was not
        # collected, and when the run placed nothing (the sibling's story).
        #
        # It reports a program-gate READING, not a fault — the run succeeded, the day was simply
        # thin — and it goes on `summary.errors`, which `escalate_alerts` below pushes, like every
        # other soft detector here (D-529). It was once held off that channel on the argument that
        # a near-daily "19 against 20" trains its reader to ignore it; that rested on 9 of 14
        # PRE-expansion confirm days under the bar, and on the 1,807-board fleet it read 0 of the
        # first 4. A frequency argument for silence expires with the population it was measured
        # on, so re-read the firing rate before re-using it.
        try:
            volume_alert = (
                check_apply_lane_volume(summary.apply_lane) if fresh_hours is None else None
            )
            if volume_alert is not None:
                console.print(f"  ! {volume_alert}", markup=False)
                summary.errors.append(volume_alert)
                _record_run_error(engine, run_id, volume_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            # The FAILURE is an ordinary soft alert and is escalatable like every other one: a
            # detector that has silently stopped working is a fault, whatever it was measuring.
            note = f"apply-lane-volume check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Buried-good-lead soft alert: a posting the judge cleared (eligible, seniority fit yes)
        # that was never delivered closed since the previous pipeline run — a good job lost below
        # the `--top` cut, which no delivery or lane detector above can see because the lead was
        # never delivered. Reads the population the funnel read. Non-fatal. Above `_emit_morning`
        # like every soft alert here.
        #
        # Digest-only, NOT escalated (D-695): it is a ranking outcome, not a fault, and while the
        # owner's queue holds hundreds of delivered, unapplied leads a closed buried one is not a
        # lost job. Escalated, it drove the healthchecks monitor DOWN after nearly every run (it
        # was the only escalated alert of run 2855), which teaches the owner to ignore DOWN. A
        # FAILURE of the check below stays escalatable: a detector that stopped working is a fault.
        try:
            buried_alert = (
                check_buried_good_lead(engine, summary.buried, run_id=run_id)
                if fresh_hours is None else None
            )
            if buried_alert is not None:
                console.print(f"  ! {buried_alert}", markup=False)
                not_escalated.add(len(summary.errors))
                summary.errors.append(buried_alert)
                _record_run_error(engine, run_id, buried_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"buried-good-lead check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Liveness-blindness soft alert. The liveness stage is fail-open by design — any
        # transport fault is `unknown`, and `unknown` is served — so a prober whose egress has
        # broken (DNS, a proxy, a blocked IP) returns `unknown` for the whole shortlist, drops
        # `dead` to zero, and ships every lead unverified while the run line still reads
        # normally. The conjunction is the signal: a high unknown share AND no gone-status at
        # all is a property of the prober, not of the postings. Non-fatal and deliberately not
        # gated on the heartbeat below — the leads this run produced are real and the run
        # succeeded, so a blind prober tickets rather than tripping the dead-man's switch.
        # Recorded on `summary.errors` (reprinted by `run_cmd`) and, because `finish_run` has
        # already committed above, made durable through `append_run_error`.
        try:
            blind_alert = check_liveness_blind(
                summary.liveness_checked, summary.liveness_unknown, summary.liveness_dead
            )
            if blind_alert is not None:
                console.print(f"  ! {blind_alert}", markup=False)
                summary.errors.append(blind_alert)
                _record_run_error(engine, run_id, blind_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"liveness-blindness check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # Corpus-regression detector (D-371) — the one collapse the checks above cannot
        # see. Intake death stays quiet because postings keep arriving; a delivery drought
        # abstains BY CONSTRUCTION, because its honest guard is "did this run judge a
        # candidate?" and a corpus that has gone entirely ineligible judged none. So a rules
        # edit or a profile fact that stops resolving leaves every existing signal green while
        # an unattended machine ships nothing for a fortnight. This compares the run's
        # candidate RATE — never a count, which an identity re-key legitimately drops by 96%
        # on a perfectly clean run — against the median of the last five comparable runs.
        # Same contract as the check above: soft, never `fatal`, appended to `summary.errors`
        # for `run_cmd` to reprint, and made durable through `append_run_error` — safe because
        # `finish_run` has already committed, and `append_run_error` cannot touch status or
        # finished_at.
        try:
            corpus_alert = check_corpus_regression(engine) if fresh_hours is None else None
            if corpus_alert is not None:
                console.print(f"  ! {corpus_alert}", markup=False)
                summary.errors.append(corpus_alert)
                _record_run_error(engine, run_id, corpus_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            note = f"corpus-regression check not run: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        # T42 gate-failed-open soft alert. The gate stage itself never raises — every seam
        # fails open and is tallied on `summary` — so this is not a try/except like its
        # siblings above, only the read of a count the stage already produced. ABOVE
        # `_emit_morning` like every soft alert here (D-477 point 7): below it the alert
        # still fires and is still recorded, but is invisible in the one artifact an
        # unattended owner reads. `gate_failed_open` counts BATCHES, not leads — see
        # `llm.gate_judge.GateStageResult`.
        # Guarded (T129) for the reason the scan-outage block above is: its `append_run_error`
        # is unprotected work sitting upstream of `_emit_morning` and the heartbeat gate.
        try:
            if summary.gate_failed_open:
                gate_alert = (
                    f"gate: {summary.gate_failed_open} batch(es) failed open this run "
                    f"({summary.gate_judged} judged clean) — the judge did not run for those "
                    "leads; they were left unchanged, never dropped"
                )
                console.print(f"  ! {gate_alert}", markup=False)
                summary.errors.append(gate_alert)
                _record_run_error(engine, run_id, gate_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! gate failed-open alert not recorded: {exc}", markup=False)
        # T107 — the ITEM-level half of the same alert, which the batch count above cannot
        # see at all. A PARTIAL answer and a per-item refusal each append a note at the GATE
        # stage, which is BELOW `escalatable_from`, so run 467 (2026-09-19, the live 04:00
        # tick) recorded `batch 5/7 partly failed open, 1 of 13 verdicts missing (label
        # 302235)`, left `gate_failed_open` at 0, and escalated nothing: that posting is still
        # open, still deterministic `uncertain`, and carries zero gate rows. Raised HERE,
        # beside its sibling and above `_emit_morning`, so the digest and the escalation
        # slice both carry it.
        #
        # `gate_sent == 0` ABSTAINS — every candidate already carried a current verdict, or
        # the stage never built a request. Zero coverage of zero items is not a coverage
        # failure, and the funnel says which of the two it was. `missing` and `refused` are
        # separate numbers in one alert because they are one question ("which leads did this
        # run fail to judge") with two causes.
        #
        # Guarded (T129) like its sibling above.
        try:
            if summary.gate_sent and (summary.gate_missing_items or summary.gate_refused_items):
                coverage_alert = (
                    f"gate: {summary.gate_missing_items} of {summary.gate_sent} judged items "
                    f"came back with no verdict and {summary.gate_refused_items} were answered "
                    "then refused — those leads were left unchanged, never dropped, and carry "
                    "no gate row at all"
                )
                console.print(f"  ! {coverage_alert}", markup=False)
                summary.errors.append(coverage_alert)
                _record_run_error(engine, run_id, coverage_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! gate coverage alert not recorded: {exc}", markup=False)
        # T107 — the FIELD-level half, and the degradation with no signal whatsoever today.
        # `_seniority_fit` folds an absent or out-of-catalog answer to `"unclear"`, which is
        # the right DELIVERY direction (it withholds nothing) and an unreadable REPORTING one:
        # `"unclear"` is also what a judge that genuinely could not tell returns, and 215 of
        # the 1,999 stored verdicts are exactly that. So a judge that silently stops emitting
        # the field that drives the seniority hold reads as a wholly successful run.
        #
        # Armed only when the hold is: with `gate.seniority_hold` off the column is inert
        # (`delivery_queries` never reads it) and an unreadable answer costs nothing. A STRICT
        # MAJORITY rather than any single miss, because this fires daily into the escalation
        # channel and one oddly-spelled answer in thirteen is noise, while the failure this
        # exists to catch — a prompt or policy drift that drops the field — hits every answer.
        #
        # Guarded (T129) like its two siblings above.
        seniority_answers = (
            summary.gate_seniority_answered
            + summary.gate_seniority_unclear
            + summary.gate_seniority_unreadable
        )
        unreadable_majority = summary.gate_seniority_unreadable * 2 > seniority_answers
        try:
            if settings.gate.seniority_hold and unreadable_majority:
                seniority_alert = (
                    "gate: `seniority_fit` was absent or out-of-catalog on "
                    f"{summary.gate_seniority_unreadable} of {seniority_answers} verdicts while "
                    "`gate.seniority_hold` is armed — every one of them reads `unclear` and "
                    "holds nothing; an explicit `unclear` is a real answer and is not counted "
                    "here"
                )
                console.print(f"  ! {seniority_alert}", markup=False)
                summary.errors.append(seniority_alert)
                _record_run_error(engine, run_id, seniority_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! gate seniority alert not recorded: {exc}", markup=False)
        # T151. THE GATE READING WENT BLIND, and this is the alert D-537 had no instrument for.
        #
        # ABOVE `_emit_morning` like every soft alert here (D-477 point 7): below it the alert
        # still fires and is still recorded, but is invisible in the one artifact an unattended
        # owner reads.
        #
        # It is a FAULT, so it goes on `summary.errors` and escalates. The count is taken over the
        # run's OWN delivered slate immediately after the gate stage judged at `gate.depth`, so on
        # a healthy run it is 0 and this is silent. A non-zero value means stored gate rows are
        # unreadable under the judge's current inputs — and per D-537 that does not merely fail to
        # ADD a hold, it RELEASES every hold those rows were carrying, with no error and no warning.
        #
        # A STRICT MAJORITY rather than any single miss, copying the seniority block above: a
        # single newly-created posting that the gate has not reached yet is normal, while the
        # failure this exists to catch — a changed fact, judge or gate version (T161) — hits every
        # lead at once.
        #
        # Armed only when the gate is: with `gate.enabled` false nothing writes gate rows at all,
        # so absence is expected rather than a fault, and the funnel's whole `gate` block is
        # already `None` for that run.
        #
        # Guarded (T129) like every sibling.
        try:
            if (
                settings.gate.enabled
                and summary.gate_readings_absent * 2 > len(summary.tailored)
                and summary.gate_readings_absent
            ):
                # A released hold on an unreadable gate reading is D-537.
                staleness_alert = (
                    "gate: no readable gate reading under the judge's current inputs for "
                    f"{summary.gate_readings_absent} of {len(summary.tailored)} delivered "
                    "lead(s) — a stored reading counts only for the same facts, `gate.model` and "
                    "gate policy/prompt version, and the read fails open, so every gate-derived "
                    "hold on them has RELEASED, not merely failed to apply. A changed "
                    "fact, judge or gate version does this silently; re-judge before trusting the "
                    "apply lane"
                )
                console.print(f"  ! {staleness_alert}", markup=False)
                summary.errors.append(staleness_alert)
                _record_run_error(engine, run_id, staleness_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! gate staleness alert not recorded: {exc}", markup=False)
        # T137. THE RUN'S IDENTITY MOVED UNDER IT. The funnel compared the identity read before
        # ranking with the END reading its manifest publishes, and they differ — so the ranking,
        # the judge's inputs, the ledger stamp and the manifest may each describe a different
        # version while the manifest names one. Reporting only: nothing is refused or re-run.
        #
        # ABOVE `_emit_morning` like every soft alert here (D-477 point 7): below it the alert
        # still fires and is still recorded, but is invisible in the one artifact an unattended
        # owner reads. Guarded (T129) like every sibling.
        try:
            if summary.identity_drift:
                drift_alert = (
                    f"run identity drifted mid-run: {', '.join(summary.identity_drift)}"
                )
                console.print(f"  ! {drift_alert}", markup=False)
                summary.errors.append(drift_alert)
                _record_run_error(engine, run_id, drift_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! identity drift alert not recorded: {exc}", markup=False)
        # T203. THE FUNNEL COUNTED ONE QUANTITY TWICE AND GOT TWO ANSWERS. The funnel records every
        # cross-check whose in-memory and from-store counts differ (run 475's
        # `lane:hiringcafe:persisted_new`, 9 against 10), and until this nothing here alerted on
        # one, so it reached only someone who opened the artifact. One alert per run, naming each
        # check as `name in_memory/from_store` — the check's own name and two integers, never its
        # note or anything a host sent.
        #
        # ABOVE `_emit_morning` like every soft alert here (D-477 point 7): below it the alert
        # still fires and is still recorded, but is invisible in the one artifact an unattended
        # owner reads. Guarded (T129) like every sibling.
        try:
            if summary.cross_check_disagreements:
                cross_check_alert = "funnel cross-check disagreement: " + "; ".join(
                    f"{check.name} {check.in_memory}/{check.from_store}"
                    for check in summary.cross_check_disagreements
                )
                console.print(f"  ! {cross_check_alert}", markup=False)
                summary.errors.append(cross_check_alert)
                _record_run_error(engine, run_id, cross_check_alert)
        except Exception as exc:  # noqa: BLE001 - a mute alert beats a lost finalize
            console.print(f"  ! cross-check alert not recorded: {exc}", markup=False)
        # LAST thing the finalize block writes, and deliberately so: the morning digest now
        # renders `summary.errors` (P3 item 7) and is the only artifact here the owner reads
        # unattended. Every handler above appends its note to that list BEFORE this runs, so a
        # funnel-write failure, a queue-sync failure and the intake-death alert all reach the
        # digest. Emitting it earlier renders the digest and THEN appends alerts nobody sees
        # until the next run — which is where the queue sync used to leave its note. Any future
        # soft alert belongs above this call for the same reason. It still comes after the
        # funnel for the original reason too: it links to `funnel-<run_id>.md` by NAME rather
        # than by the WrittenArtifact above, so it renders that link even when the funnel itself
        # failed to write (the name is deterministic from run_id either way).
        clock.mark("soft_detectors", console=console)
        try:
            summary.morning = _emit_morning(engine, settings, summary, day_dir)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            # Recorded, not just printed — the same asymmetry the funnel handler above closes
            # (D-287). The morning artifact is the owner's daily digest (P3 item 7); a swallowed
            # write left only a console line that no unattended run is read from, so the note now
            # also reaches `summary.errors` (which `run_cmd` reprints) and the `runs` row via
            # `append_run_error`. Still fail-open: a digest write is not the run's outcome — and
            # the heartbeat gate below, not this handler, is what makes the failure carry.
            note = f"morning artifact not written: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        clock.mark("morning", console=console)
        # Dead-man's-switch: ping the monitor ONLY on a clean outcome, so a failed or
        # crashed run (fatal set above, or set-before-raise on the crash path) stays silent
        # and the external monitor still alerts. Gated on `fatal`, not on reaching a return —
        # the late guards fall through here with `fatal` set. Swallowed like the emits above:
        # telemetry must never be the thing that fails the run (D-076). No-op unless the
        # operator set BOARDWATCH_HEARTBEAT_URL, so it is off by default for every other user.
        #
        # Also gated on the funnel having been written. A run whose funnel write failed stays
        # non-fatal (fail-open, D-287), but its authoritative record is missing — B1, B5 and the
        # Gate P3 clean-run count are all read out of that artifact — so a green ping would
        # assert a trustworthy run that never fully recorded itself. Withholding the ping makes
        # the monitor alert on that state instead. `summary.funnel` is None exactly when
        # `_emit_funnel` raised above.
        #
        # And gated on the morning digest, for a reason that did NOT hold before the digest
        # began rendering `summary.errors`. Until then it was a convenience view of facts the
        # funnel already held, and gating on it would have paged daily over a reporting bug. It
        # is now the only channel by which a soft alert reaches an absent owner: the console
        # goes to a log file nobody opens, `runs.errors_json` is queried by nothing, and the
        # funnel buries an alert a thousand lines deep in a file that is searched rather than
        # read. A run whose digest did not write therefore delivered its leads and delivered
        # none of its warnings, and looked identical to a run that had nothing to warn about —
        # which is the exact silent-degradation class the heartbeat gate exists to break.
        #
        # A persistent digest bug will now page every day, and that is the intended cost: over a
        # fortnight of unattended running it means a fortnight of blind operation, and one alert
        # a day is proportional to that. The switch is not being overloaded with a new claim,
        # either — the funnel clause above already moved its meaning from "a run happened" to
        # "a run happened and recorded itself", and this extends the same predicate to the one
        # record that is actually delivered. Withholding a ping never fails the run, never
        # changes `runs.status` and never discards a lead; the leads still ship.
        #
        # The ping's own outcome is recorded, not discarded. A ping the monitor REFUSES — a
        # rotated token, a deleted check, an endpoint answering 500 — is indistinguishable from
        # a healthy run to everything downstream: the monitor sees no ping and cannot tell a
        # refused one from a machine that never woke up, and boardwatch's silence reads as
        # health. `send_heartbeat` returns `None` for both quiet outcomes (acknowledged, or no
        # URL configured — an unset URL must never raise an alert, it is the default), so a
        # string here means a ping was attempted and did not land. Handled like every soft alert
        # above: printed, onto `summary.errors` for `run_cmd` to reprint, and made durable
        # through `append_run_error` because `finish_run` has long since committed.
        #
        # This is the ONE alert that cannot reach the digest, and that is structural rather than
        # an oversight to tidy up later. The rule the digest imposes — a soft alert belongs
        # ABOVE `_emit_morning` — cannot hold for an alert raised by the gate whose job is to
        # observe whether `_emit_morning` succeeded; pinging earlier to buy the digest would
        # break the two clauses in this very condition. So this note reaches the console (the
        # launchd log on an unattended run) and `runs.errors_json`, and no artifact — nothing
        # reads a prior run's error list, so it will not surface in tomorrow's digest either.
        # That is a real loss and it is stated rather than papered over; it is also strictly
        # smaller than what it replaces, which was no trace of any kind.
        #
        # Still strictly fail-open (D-076): no `fatal`, no raise, no retry, no second ping. The
        # broad `except` also covers `append_run_error`, so a store that refuses the write costs
        # a console line and never the run.
        #
        # And gated, finally, on the run having DURABLY FINISHED (T129). The three clauses above
        # all ask whether the run reported itself; none of them asks whether it closed its own
        # row. `finish_run` raising leaves `status='running'` and `finished_at` NULL while
        # `fatal` stays None and both artifacts write — so until this clause the ping fired for
        # a run that, to every later reader of the store, never ended. Runs 310 and 312 sat in
        # exactly that state for 35.2 hours and were closed by the reaper; nothing else noticed.
        # This is the cheapest possible statement of the switch's own premise: the monitor is
        # told a run succeeded only when the run said so somewhere that outlives the process.
        if (
            fresh_hours is None
            and summary.fatal is None
            and summary.funnel is not None
            and summary.morning is not None
            and summary.terminal_status_persisted
        ):
            try:
                heartbeat_alert = send_heartbeat()
                if heartbeat_alert is not None:
                    console.print(f"  ! {heartbeat_alert}", markup=False)
                    summary.errors.append(heartbeat_alert)
                    _record_run_error(engine, run_id, heartbeat_alert)
            except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
                console.print(f"  ! heartbeat not sent: {exc}", markup=False)
        clock.mark("heartbeat", console=console)
        # Escalation, and it belongs HERE — below `_emit_morning` and below the heartbeat gate —
        # which is the one place in this block that is NOT a mistake. The rule the digest imposes
        # ("a soft alert belongs ABOVE `_emit_morning`") is about where an alert is RAISED. This
        # raises nothing: it REPORTS the alerts every handler above already raised, so it has to
        # run after the last of them or it would send a payload missing exactly the alerts that
        # arrived latest. **A mechanical rebase that "fixes" this upward into the alert block
        # silently truncates the report** — the same class of accident the ordering invariant
        # exists to catch, running the other way.
        #
        # Below the heartbeat specifically, so `summary.errors` already carries a REFUSED PING by
        # the time it is read. That is the single alert most worth escalating: it means the
        # dead-man's switch itself is not reporting, so the monitor's silence can no longer be
        # trusted to mean health. The cost of this order is that a failure of the escalation POST
        # cannot itself be escalated — it is recorded like every other soft alert and no further.
        # Something has to be last; this is the cheapest thing to lose.
        #
        # Why it exists at all: the heartbeat gate above is satisfied by a run that is merely
        # non-fatal, so a run that raised every alert in this block still pings GREEN. While the
        # owner is at the machine that is fine — the digest carries the alerts. Unattended it is
        # not: the digest is a local file in no synced folder, so a fortnight of degraded runs
        # reads as a fortnight of healthy ones. Presence-gated and unset by default (D-076
        # fail-open), so this is a no-op for anyone who has not configured an endpoint.
        try:
            # The SLICE, never the whole list — see `escalatable_from` above. A stage error is
            # not an alert, and escalating one is how this channel would train its reader to
            # ignore it.
            escalation_alert = escalate_alerts(
                run_id,
                tuple(
                    alert for i, alert in enumerate(summary.errors)
                    if i >= escalatable_from and i not in not_escalated
                ),
            )
            if escalation_alert is not None:
                console.print(f"  ! {escalation_alert}", markup=False)
                summary.errors.append(escalation_alert)
                _record_run_error(engine, run_id, escalation_alert)
        except Exception as exc:  # noqa: BLE001 - never mask the run's own outcome
            # Durable, not print-only like the heartbeat's fallback next door. A permanently
            # misconfigured URL — a typo'd port raises `httpx.InvalidURL`, which is NOT an
            # `HTTPError` — would otherwise cost one console line per run into a launchd log
            # nobody opens, with no record anywhere: the exact silent degradation this feature
            # exists to end. `append_run_error` is safe here because `finish_run` committed long
            # ago and it can touch neither status nor finished_at.
            note = f"alert escalation not sent: {exc}"
            console.print(f"  ! {note}", markup=False)
            summary.errors.append(note)
            _record_run_error(engine, run_id, note)
        clock.mark("escalation", console=console)
        summary.stage_durations = list(clock.durations)


def _finish_run_with_one_retry(
    engine: Engine, run_id: int, *, errors: list[str], status: str
) -> None:
    """`finish_run`, re-attempted exactly ONCE before the caller gives up (T129).

    A bounded re-attempt is safe here precisely because `finish_run` owns its transaction
    (`engine.begin()`): a raise rolled the whole read-modify-write back, so there is no half
    of it to repair and the second attempt writes what the first meant to. That also bounds
    what a duplicate could cost — the attempt that raised committed nothing, so `errors` is
    appended once, not twice.

    ONE re-attempt, no loop and no sleep. The fault this converts is contention — another
    writer holding the store past the engine's own `busy_timeout`, which is already the wait
    budget — and a loop would add unbounded delay inside a `finally` that may already be
    unwinding an exception. If the second attempt fails, the store is not momentarily busy and
    the honest move is to raise: the caller records the failure where it can, leaves the row
    `running` for the reaper, and withholds the heartbeat.
    """
    try:
        finish_run(engine, run_id, errors=errors, status=status)
    except Exception:  # noqa: BLE001 - one bounded re-attempt, then the caller's handler
        finish_run(engine, run_id, errors=errors, status=status)


def _load_board_coverage(
    engine: Engine, run_id: int, console: Console
) -> BoardCoverageReport | None:
    """This run's board-coverage report, or `None` if it could not be read (D-274).

    Scoped to THIS run's `board_scans` rows, not the latest scanned run: the artifact is
    stamped with a run number and must describe that run's boards. Every run before the
    coverage columns existed therefore reports honestly rather than borrowing a later run's
    numbers.

    Catches broadly and on purpose. `load_board_coverage` already degrades a single bad ROW
    to `unreadable`, but a store whose schema predates the four columns raises
    `OperationalError` for the whole SELECT, and this is called from a `finally` that may
    already be unwinding an exception. A reporting failure must cost this section only --
    letting it escape would lose the entire funnel, which is the artifact that explains the
    run.
    """
    try:
        with engine.connect() as conn:
            return build_board_coverage_report(load_board_coverage(conn, run_id=run_id))
    except Exception as exc:  # noqa: BLE001 - a mute section beats a missing artifact
        console.print(f"  ! board coverage not measured: {exc}", markup=False)
        return None


def _capture_run_start(
    engine: Engine,
    settings: Settings,
    console: Console,
    summary: PipelineSummary,
    *,
    code: CodeProvenance | None,
    boards_attempted: int,
    skip_scan: bool,
    project: bool,
    liveness_prober: bool,
    top_n: int,
) -> None:
    """T137. The run's identity and execution provenance, read before ranking. `code` is the
    commit read when the run started (F11), not here.

    HERE because it is the first point at which every run has a `runs` row and a schema — the
    scan minted the row, or `ensure_run` did — and it is before the lane apply, the ranker, the
    judge and the ledger stamp, each of which reads the inputs again. The scan itself reads none
    of the six, so an edit landing during it is one every later stage sees alike.

    The identity goes through `read_run_identity`, the function the manifest is built with, so
    `collect_run_funnel` can compare its END reading against this one field by field.

    Both halves are REPORTING and fail open, separately so one cannot cost the other. A failure
    is printed and leaves the field `None`, which the funnel publishes as NOT MEASURED / not
    recorded. It is not appended to `summary.errors`: this sits upstream of the stage that owns
    the read — a profile nobody can parse fails here and then fails the ranker, which names it
    as the run's fatal — and a reporting read must never add a line to a run it did not fail.
    """
    try:
        with engine.connect() as conn:
            summary.provenance = read_execution_provenance(
                conn,
                settings,
                code=code,
                boards_attempted=boards_attempted,
                skip_scan=skip_scan,
                project=project,
                liveness_prober=liveness_prober,
                top_n=top_n,
            )
    except Exception as exc:  # noqa: BLE001 - provenance must never fail a run
        console.print(f"  ! execution provenance not recorded: {exc}", markup=False)
    try:
        with engine.connect() as conn:
            summary.start_identity = read_run_identity(conn, settings)
    except Exception as exc:  # noqa: BLE001 - reporting only; the ranker owns this read's failure
        console.print(f"  ! run identity not read at start, drift unmeasured: {exc}", markup=False)


def _relinked_routes(
    routes: ApplyRoutes | None, urls: Mapping[int, str]
) -> dict[int, bool]:
    """posting id -> whether the link written after ranking is direct, by the routes the ranker
    classified with. `None` (the share classified nothing) classifies nothing."""
    if routes is None:
        return {}
    return {posting_id: routes.is_direct_auto(url) for posting_id, url in urls.items()}


def _first_request_offset(first_at: float | None, dispatch_started: float | None) -> float | None:
    """Seconds from the start of dispatch to a host's first request, both `time.monotonic()`
    readings, or None when either was not measured (T360)."""
    if first_at is None or dispatch_started is None:
        return None
    return max(0.0, first_at - dispatch_started)


def _emit_funnel(
    engine: Engine,
    settings: Settings,
    summary: PipelineSummary,
    scan_summary: ScanSummary | None,
    day_dir: Path,
    console: Console,
) -> WrittenArtifact:
    """Collect the funnel from the store and write both halves beside the day's leads.

    T361: each section's collection is timed and printed as it closes, one line per section
    under the `funnel` tail line, and kept in the artifact (`section_timings`). The final write
    is printed but cannot be in the file it writes.
    """
    sections = SectionClock(lambda row: _print_part(console, "funnel", row.name, row.seconds))
    if summary.board_coverage_seconds is not None:
        sections.add("board_coverage", summary.board_coverage_seconds)
    # T117. Read from the STORE, not from `scan_summary`: this is a STANDING population over
    # the whole scan history, and a board in it may not have been attempted this run at all.
    # `None` on a `--no-scan` run, on the `fetch_cost` rule below — the history is then a run
    # older than the artifact, and `()` would read as a measured all-clear.
    watched_never_complete = None
    # T126. The second cohort, read on the same connection and under the same rule: `None` on a
    # `--no-scan` run, because the scan history is then a run older than the artifact and `()`
    # would read as a measured all-clear. `utcnow()` is taken once so every board's age is
    # measured against one instant.
    watched_stale_complete = None
    if scan_summary is not None:
        with engine.connect() as conn:
            with sections.time("watched_never_complete"):
                watched_never_complete = watched_boards_never_complete(conn)
            with sections.time("watched_stale_complete"):
                watched_stale_complete = watched_boards_stale_complete(
                    conn, now=utcnow(), sweep_nights=sweep_nights_by_provider(settings)
                )
    funnel = collect_run_funnel(
        engine,
        settings,
        run_id=summary.run_id,
        scan=ScanContext(
            ran=scan_summary is not None,
            boards_attempted=scan_summary.companies if scan_summary else 0,
            boards_complete=summary.scan_boards_complete,
            # Read off `scan_summary` for the same reason `boards_attempted` and `fetch_cost`
            # above are: these two complete the partition of `boards_attempted` and nothing
            # else in the pipeline consumes them, so carrying them through `PipelineSummary`
            # would add two fields with one reader apiece.
            boards_partial=scan_summary.partial if scan_summary else 0,
            boards_unchanged=scan_summary.unchanged if scan_summary else 0,
            boards_head=scan_summary.head if scan_summary else 0,
            boards_failed=summary.scan_boards_failed,
            dead_boards=tuple(b.label for b in scan_summary.newly_dead) if scan_summary else (),
            silent_boards=(
                tuple((b.label, b.error) for b in scan_summary.silent_boards)
                if scan_summary else ()
            ),
            postings_seen=summary.scan_postings_seen,
            # Read off `summary`, not `scan_summary` directly: unlike `boards_partial`/
            # `boards_unchanged` above, the run log (`cli/run_cmd.py`) needs this too, and
            # `_emit_funnel` sees nothing `run_cmd` does not also see through `PipelineSummary`.
            empty_complete_guarded=tuple(summary.scan_empty_complete_guarded),
            # T74. Read straight off `scan_summary`, like `boards_partial` above and unlike
            # `empty_complete_guarded`: nothing outside this artifact consumes them, so routing
            # them through `PipelineSummary` would add two fields with one reader apiece.
            throttle_retries=0 if scan_summary is None else scan_summary.throttle_retries,
            throttle_exhausted=(
                () if scan_summary is None else tuple(scan_summary.throttle_exhausted)
            ),
            boards_retried=0 if scan_summary is None else scan_summary.retried,
            boards_retried_better=0 if scan_summary is None else scan_summary.retried_better,
            boards_retry_not_asked=0 if scan_summary is None else scan_summary.retry_not_asked,
            # `None` when no scan ran, so the artifact distinguishes "not measured" from
            # "measured and empty" (D-330). A lane never reaches the timing seam and is
            # deliberately absent rather than present at zero.
            fetch_cost=None if scan_summary is None else tuple(
                ProviderFetchCost(
                    provider=provider, boards=cost.boards,
                    seconds=cost.seconds, untimed=cost.untimed,
                )
                for provider, cost in scan_summary.fetch_cost.items()
            ),
            host_cost=None if scan_summary is None else tuple(
                HostFetchCost(
                    host=host, requests=cost.requests, attempts=cost.attempts,
                    span_seconds=cost.span_seconds, service_seconds=cost.service_seconds,
                    pace_seconds=cost.pace_seconds, lock_wait_seconds=cost.lock_wait_seconds,
                    in_flight=cost.in_flight,
                    first_request_seconds=_first_request_offset(
                        cost.first_at, scan_summary.dispatch_started
                    ),
                )
                for host, cost in scan_summary.host_cost.items()
            ),
            watched_never_complete=watched_never_complete,
            watched_stale_complete=watched_stale_complete,
            # T354e. Read straight off `scan_summary`, like `throttle_retries`:
            # nothing outside this artifact consumes them. `open` is the
            # coordinator's own store read after the scan, never the tally's
            # arithmetic. `None` when no scan ran, on the `fetch_cost` rule.
            pending_details=(
                None
                if scan_summary is None
                else PendingDetailReport(
                    healed=scan_summary.pending_healed,
                    failed=scan_summary.pending_failed,
                    deferred=scan_summary.pending_deferred,
                    gone=scan_summary.pending_gone,
                    expired=scan_summary.pending_expired,
                    dropped=scan_summary.pending_dropped,
                    retry_gets=scan_summary.pending_retry_gets,
                    open=scan_summary.pending_open or 0,
                )
            ),
        ),
        shortlist=summary.shortlist,
        liveness=LivenessCheck(
            checked=summary.liveness_checked,
            dead=summary.liveness_dead,
            unknown=summary.liveness_unknown,
            gone_after_redirect=summary.liveness_gone_after_redirect,
            struck=summary.liveness_struck,
            closed=summary.liveness_closed,
            strikes_cleared=summary.liveness_strikes_cleared,
            rejected_by_live_text=(
                None if summary.liveness_checked is None else len(summary.live_text_rejected_ids)
            ),
            swept_by_live_text=summary.live_text_swept,
        ),
        # D-325. `None` when the sweep did not run — never a block of zeros.
        death_probe=summary.death_probe,
        # T96. `None` when the form sweep did not run (no fetcher, budget 0, or it raised) —
        # never a block of zeros. Reachable at all only because the sweep is hoisted above this
        # call; it used to run inside `_sync_queue`, which is downstream of this artifact.
        form_questions=summary.form_questions,
        resume_sweep=summary.resume_sweep,
        # T42. `None` when `gate.enabled` was False this run — never a block of zeros, which
        # would claim a measurement nobody took.
        gate=(
            GateCounters(
                judged=summary.gate_judged,
                eligible=summary.gate_eligible,
                ineligible=summary.gate_ineligible,
                uncertain=summary.gate_uncertain,
                failed_open_batches=summary.gate_failed_open,
                beyond_slate=summary.gate_beyond_slate,
                candidates=summary.gate_candidates,
                cached=summary.gate_cached,
                sent=summary.gate_sent,
                missing_items=summary.gate_missing_items,
                refused_items=summary.gate_refused_items,
                seniority_answered=summary.gate_seniority_answered,
                seniority_unclear=summary.gate_seniority_unclear,
                seniority_unreadable=summary.gate_seniority_unreadable,
                seniority_skipped=summary.gate_seniority_skipped,
                readings_absent=summary.gate_readings_absent,
                maintenance_skipped=summary.fresh_hours is not None,
                refresh_budget=settings.gate.refresh_budget,
                refresh_candidates=summary.gate_refresh_candidates,
                refresh_sent=summary.gate_refresh_sent,
                refresh_pending_after=summary.gate_refresh_pending_after,
                backlog_budget=settings.gate.backlog_budget,
                backlog_candidates=summary.gate_backlog_candidates,
                backlog_unjudgeable=summary.gate_backlog_unjudgeable,
                backlog_sent=summary.gate_backlog_sent,
                backlog_judged=summary.gate_backlog_judged,
                backlog_eligible=summary.gate_backlog_eligible,
                backlog_ineligible=summary.gate_backlog_ineligible,
                backlog_uncertain=summary.gate_backlog_uncertain,
                backlog_failed_open_batches=summary.gate_backlog_failed_open,
                backlog_breaker_skipped=summary.gate_backlog_breaker_skipped,
            )
            if settings.gate.enabled
            else None
        ),
        stage_durations=summary.stage_durations,
        tailored=[
            (
                lead.posting_id, lead.company, lead.title, lead.out_dir, lead.pdf_built,
                lead.pending_tailor,
            )
            for lead in summary.tailored
        ],
        tailor_failed=summary.tailor_failed,
        execution_deferred=len(summary.execution_deferred_ids),
        execution_deferred_after_projection=summary.execution_deferred_after_projection,
        # P5a — the run's own verdict decides whether the artifact carries a `projection` stage.
        # `None` means `--project` was never passed and there is nothing to report; it is
        # deliberately distinct from `AVAILABLE` (see `PipelineSummary.projection_availability`),
        # and it is read here rather than testing the counter for emptiness, which is a different
        # question with two legitimate answers.
        projection_ran=summary.projection_availability is not None,
        projection_outcomes=summary.projection_outcomes,
        rewrite_rows=summary.rewrite_rows,
        # Already loaded once above; the morning artifact receives this identical object.
        board_coverage=summary.board_coverage,
        # D7. Passed straight through — a lane's counters are in-memory tallies of requests it
        # made, so there is nothing to read back out of the store for them. What the lane
        # PERSISTED is recounted independently anyway: its postings arrive in the per-source
        # table under `company_source='lane'`, through a query that never saw this list.
        lanes=summary.lanes,
        # P4 item 6: one coverage report per lead, same order as `tailored`, for the funnel's
        # coverage summary. Mirrors how `rewrite_rows` is passed separately, not via the Lead.
        coverages=[lead.coverage for lead in summary.tailored],
        start_identity=summary.start_identity,
        execution_provenance=summary.provenance,
        tenant_assumptions=(
            None
            if summary.tenant_ranker is None
            else TenantAssumptionReport(
                ranker=summary.tenant_ranker, review=summary.tenant_review,
                lanes={
                    lane.name: lane.not_attemptable
                    for lane in summary.lanes if lane.not_attemptable is not None
                },
            )
        ),
        # D-674. Built from the id sets the cohort guard already reconciles. A run whose ranker
        # never ran gets a `not_measured` report, never counts.
        direct_share=attribute(
            summary.direct_share_tally,
            liveness_ran=summary.liveness_checked is not None,
            gate_armed=settings.gate.enabled,
            projection_ran=summary.projection_availability is not None,
            dead_ids=summary.dead_lead_ids,
            live_text_ids=summary.live_text_rejected_ids,
            gate_excluded_ids=summary.gate_excluded_ids,
            beyond_slate_ids=summary.beyond_slate_ids,
            execution_deferred_ids=summary.execution_deferred_ids,
            projection_failed_ids=summary.projection_failed_ids,
            tailor_failed_ids=summary.tailor_failed_ids,
            delivered={lead.posting_id: lead.pending_tailor for lead in summary.tailored},
            relinked=_relinked_routes(summary.direct_routes, summary.relinked_urls),
        ),
        direct_routes=summary.direct_routes,
        errors=summary.errors,
        board_moves=summary.board_moves,
        fatal=summary.fatal,
        sections=sections,
    )
    # Before the write, so a failure to render the artifact still leaves the volume alert its
    # number — the funnel is the only place this cohort is built, and losing both to one
    # rendering fault would take out B8's instrument as well as its record.
    summary.apply_lane = funnel.apply_lane
    # T137. Same placement, same reason: the drift alert reads the answer the funnel computed.
    funnel = replace(funnel, fresh_hours=summary.fresh_hours)
    summary.identity_drift = funnel.identity_drift
    # T203. Same placement, same reason.
    summary.cross_check_disagreements = funnel.disagreements
    # Same placement, same reason: the buried alert reads the population the funnel read.
    summary.buried = funnel.buried
    write_start = perf_counter()
    written = write_run_funnel(funnel, day_dir)
    _print_part(console, "funnel", "write", perf_counter() - write_start)
    return written


def _print_part(console: Console, tail: str, part: str, seconds: float) -> None:
    """T361. One timed part of a tail stage, indented under that stage's own `tail` line."""
    try:
        console.print(
            f"    tail {tail}.{part} → {utcnow().isoformat()} UTC · {seconds:.3f}s", markup=False
        )
    except Exception:  # noqa: BLE001 - a timing line must never fail the artifact or the queue
        pass


def _strongest_evidence(audit: AuditView | None) -> tuple[str | None, str | None]:
    """The strongest cleared requirement's quote, or the eligibility rationale.

    "Strongest" is the longest non-empty quote among `met` requirements — the most specific
    evidenced span available. Falls back to the first requirement carrying a rationale (any
    disposition) when no `met` requirement has a usable quote — e.g. an INELIGIBLE verdict, or
    a met requirement whose stored span failed to resolve. Returns `(None, None)`, never a
    fabricated string, when the audit itself is absent or carries nothing usable.
    """
    if audit is None:
        return None, None
    met_quotes = [req.quote for req in audit.requirements if req.disposition == "met" and req.quote]
    if met_quotes:
        return "quote", max(met_quotes, key=len)
    for req in audit.requirements:
        if req.rationale:
            return "rationale", req.rationale
    return None, None


def _emit_morning(
    engine: Engine,
    settings: Settings,
    summary: PipelineSummary,
    day_dir: Path,
) -> WrittenArtifact:
    """Build the morning artifact (P3 item 7) from this run's already-tailored leads and write
    it beside the funnel.

    Sourced from `summary.tailored` — the SAME population the funnel's Leads table carries —
    never from `digest`/`notify`, which are cursor-scoped to "new since last look" and would
    silently drop a re-tailored lead whose posting was not `new` this run. `why`/`score` were
    already computed once by the ranker and threaded onto `TailoredLead`; `apply_url` is a
    fresh `postings.url` join (one query for every posting_id, mirroring `reports/notify.py`);
    the verdict label and evidence span come from a per-lead `load_audit` call reusing this
    run's own (profile_hash, rules_hash) identity, so the label agrees with what `top`/`show`
    would render for the same posting right now.
    """
    posting_ids = [lead.posting_id for lead in summary.tailored]
    catalog = load_rules(settings.config_dir)

    with engine.connect() as conn:
        identity = current_identity(conn, settings)
        profile_hash, rules_hash = identity if identity is not None else (None, None)
        urls: dict[int, str | None] = {}
        if posting_ids:
            urls = {
                int(row.id): row.url
                for row in conn.execute(
                    select(postings.c.id, postings.c.url).where(postings.c.id.in_(posting_ids))
                ).all()
            }
        provenance = lead_provenance(conn, posting_ids)
        rows: list[MorningLead] = []
        for lead in summary.tailored:
            audit = load_audit(
                conn, lead.posting_id, catalog, profile_hash=profile_hash, rules_hash=rules_hash
            )
            evidence_kind, evidence_text = _strongest_evidence(audit)
            prov = provenance.get(lead.posting_id)
            board = f"{prov.provider}:{prov.board_slug}" if prov is not None else "unknown"
            rows.append(
                MorningLead(
                    posting_id=lead.posting_id,
                    title=lead.title,
                    company=lead.company,
                    board=board,
                    score=lead.score,
                    tier=lead.tier,
                    why=lead.why,
                    verdict_label=(
                        audit.presentation.value if audit is not None else "no_audit_on_record"
                    ),
                    apply_url=urls.get(lead.posting_id),
                    pdf_path=str(lead.pdf_path) if lead.pdf_path is not None else None,
                    evidence_kind=evidence_kind,
                    evidence_text=evidence_text,
                    coverage=lead.coverage,
                )
            )

    artifact = build_morning(
        run_id=summary.run_id,
        funnel_name=f"funnel-{summary.run_id}.md",
        leads=rows,
        # The SAME object the funnel got, not a second load — see the call site.
        board_coverage=summary.board_coverage,
        # The same two the funnel receives, from the same lists, and passed the same way. The
        # digest is the artifact the owner actually opens, so an alert that only reached the
        # funnel reached nobody during an unattended fortnight. Passed rather than re-derived:
        # one writer, one list, so the two artifacts cannot drift about what this run raised.
        errors=summary.errors,
        board_moves=summary.board_moves,
        fatal=summary.fatal,
    )
    return write_morning(artifact, day_dir)


def _interleave(first: list[str], second: list[str]) -> list[str]:
    """Both lists represented from the front, so a capped view cannot fall inside just one.

    Taken one from each in turn rather than concatenated: the caller shows the first three, and a
    concatenation ordered lead-then-folder would let three lead failures suppress every folder
    cause. Order within each kind is preserved.
    """
    merged: list[str] = []
    for pair in zip_longest(first, second):
        merged.extend(item for item in pair if item is not None)
    return merged


#: How many times the run asks for the queue lock before recording the sync as skipped (F5). The web
#: server holds that lock for every skip, apply and report while it reconciles, and its store reads
#: alone measured 7.2 s on the live store, so one refusal is routine while the owner triages. Four
#: asks ten seconds apart wait out a few of those holds — about thirty seconds — and a lock still
#: held after that is recorded rather than waited on further, since the run is in its `finally`.
QUEUE_LOCK_ATTEMPTS = 4
#: Seconds between those asks. Read by name at call time so a test can pin it to zero.
QUEUE_LOCK_RETRY_SECONDS = 10.0


def _sync_queue(
    engine: Engine,
    settings: Settings,
    console: Console,
    *,
    queue_root: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Drain, then rebuild, the delivery queue on disk from what the store says (design §4.3).

    **Reconcile first**, the same order and for the same reason as `delivery/server.py`'s
    `prime_queue`: a lead the owner applied to through the review page is no longer in
    `delivered_unapplied`, so only `reconcile_queue` can move its folder into `_applied/`.
    Draining is also why this is not gated on `summary.tailored` and why the call site sits in
    the run's `finally` — a day that arrived with nothing still has to retire what the owner
    acted on since yesterday, and a run that aborted early is not a reason to leave an applied
    lead sitting in the queue.

    Neither entry point raises on contention: both report `contended=True`, so a scheduled run
    colliding with a serving web app is a normal outcome. This asks again, `QUEUE_LOCK_ATTEMPTS`
    times, and only a lock held across every ask raises `QueueLockHeldError` — a skipped sync is
    recorded by the caller, not silent (F5). Both entry points also report per-lead failures
    inside their report rather than raising; those failures are returned so the caller can record
    them durably, and they are still never re-raised here.

    **ONE STRING PER FAILURE, NOT A COUNT.** `LeadFailure` and `FolderFailure` each already carry
    a `detail`, and this function used to discard both and return `len()`. So the run line and
    `runs.errors_json` said `4 lead folder(s) failed` with the cause recorded nowhere — which is
    the same invisibility the block comment at the call site escalated this to fix, just one step
    further along: a number with no reason is not something an unattended owner can act on. Run
    139 is the measured case, and diagnosing its four took a store-versus-disk reconstruction that
    the detail strings would have answered outright.

    **THE TWO KINDS ARE RETURNED SEPARATELY, not concatenated.** The caller shows only the first
    few, so a flat list ordered sync-then-drain would let three lead failures hide every folder
    failure behind them. Keeping them apart lets the caller sample from both, and it does so
    without classifying anything by string-matching a message.

    Control characters are stripped from each detail: a queue folder may have been RENAMED by the
    owner (`_index` supports exactly that), so its name is untrusted text that reaches a one-line
    console print and a Markdown bullet in the morning digest.

    `queue_root=None` (the default, when `run --queue-root` was not passed) falls back to
    `DEFAULT_QUEUE_ROOT`, read from this module's namespace at call time rather than captured in a
    default argument, so a test can still redirect the fallback by name; a `Settings` field would
    add four separately gated registration sites for a path no config file needs to carry.
    """
    root = queue_root if queue_root is not None else DEFAULT_QUEUE_ROOT
    # T361. Each part prints under the `queue_sync` tail line as it closes, so a slow sync names
    # where its time went. Log only: the funnel is written before this runs.
    started = perf_counter()
    with engine.connect() as conn:
        # The owner's name for the résumé filename, resolved by the one function that already
        # owns that question (`answers.yaml` first, the authored résumé's header second). On its
        # OWN connection, closed before the queue pass: a connection that has read holds its
        # snapshot, and the plan must read one taken after the queue lock is held (T135).
        owner_name = resolve_owner_name(conn, settings.config_dir)
    _print_part(console, "queue_sync", "owner_name", perf_counter() - started)
    # Contention used to change only the console line below, so a run that lost the lock to the
    # web server delivered leads with no folder and said so nowhere else (F5). Asked a bounded
    # number of times; still held after that, it RAISES the queue's own typed error, which the
    # call site's handler records in `summary.errors` and `runs.errors_json` above
    # `_emit_morning` like every other queue failure — and, like them, never fails the run.
    for attempt in range(1, QUEUE_LOCK_ATTEMPTS + 1):
        drained, synced = refresh_queue(
            engine, root=root, owner_name=owner_name,
            on_part=lambda part, seconds: _print_part(console, "queue_sync", part, seconds),
        )
        if not (synced.contended or drained.contended):
            break
        if attempt == QUEUE_LOCK_ATTEMPTS:
            raise QueueLockHeldError(
                f"the queue lock under {root} was still held after {QUEUE_LOCK_ATTEMPTS} "
                f"attempts {QUEUE_LOCK_RETRY_SECONDS:g}s apart; no folder was written or drained"
            )
        sleep(QUEUE_LOCK_RETRY_SECONDS)
    console.print(
        f"  queue → {root}: {synced.created} new, {synced.updated} updated, "
        f"{synced.unchanged} unchanged, {synced.moved + drained.moved} moved, "
        f"{synced.retired} retired, {synced.repaired} repaired, "
        f"{synced.renamed} owner files renamed, "
        f"{synced.failed + drained.failed} failed",
        markup=False,
    )
    # Both halves of the partition: a lead `sync_queue` could not write, and a folder
    # `reconcile_queue` could not move. They are one list to the caller because the answer to
    # either is the same — the queue on disk no longer matches what the store says was delivered.
    # Named by what each report identifies its failures BY, which differs for a reason:
    # `sync_queue` works from the database and knows the posting, `reconcile_queue` works from
    # disk and knows only the folder.
    return (
        [f"posting {item.posting_id}: {_oneline(item.detail)}" for item in synced.failures],
        [f"folder {_oneline(item.folder)}: {_oneline(item.detail)}" for item in drained.failures],
    )


def _sweep_form_questions(
    conn: SAConnection,
    settings: Settings,
    console: Console,
    fetcher: Fetcher | None,
    summary: PipelineSummary,
) -> FormQuestionSweep | None:
    """Ask Greenhouse for the APPLICATION FORM behind each delivered lead, once per version.

    BEFORE `reconcile_queue` and `sync_queue`, on its OWN connection (T96): the caller opens one,
    hands it here, and closes it before the queue opens its own. It used to share the queue's
    connection, which is why the two orderings are worth keeping apart — what the queue needs is
    that the cache is DURABLE before it reads, not that it was written on the same handle, and
    `sweep_form_questions` commits each row as it lands. So a lead whose form was fetched this run
    still reaches the right lane on this run rather than the next one, and the counts now also
    reach the run funnel, which is written between this call and the queue sync and could not
    carry them while the sweep ran downstream of it.

    It is the one network read on the delivery path and the only place `delivery/` fetches
    anything.

    **The web server deliberately does NOT call this.** `prime_queue` and the reconcile endpoint
    run inside a request, where a network read would hold the page; they see whatever this pass
    cached, which is the same fail-open state as a board that has not been asked yet.

    `None` means UNMEASURED, never zero: no fetcher was supplied, the budget is 0 (disarmed), or
    the sweep raised. Caught rather than propagated for the reason the call site's own block
    comment gives -- the queue holds COPIES of work the run already delivered, so a fault here
    must cost the extra reach and nothing else.

    A RAISE is recorded on `summary.errors` as well as printed (T134), and that is a different
    question from whether it is fatal -- it is not. Fail-open keeps the lead in the apply lane,
    which is where it already was; silence makes a run that asked no board anything read
    identically, in the funnel and everywhere downstream of it, to a run whose queue was clean.
    The two disarmed arms above stay unrecorded: "nobody asked" is a setting, not a fault.

    **`fetcher is None` is the whole reason this is not built here**, and it is a test-suite
    property as much as an API one: `make check` runs on three operating systems and must make no
    request of its own, while fixtures across the suite carry real `boards.greenhouse.io` posting
    URLs. A `Fetcher` constructed in this function would put the gate on the network the first
    time one of them reached a delivered lead. `run_cmd` supplies the only one that exists.
    """
    if fetcher is None or settings.form_question_fetch_budget <= 0:
        return None
    try:
        return sweep_form_questions(
            conn,
            fetcher=fetcher,
            budget=settings.form_question_fetch_budget,
        )
    except Exception as exc:  # noqa: BLE001 - never cost the queue its own sync
        note = f"application forms: sweep failed ({type(exc).__name__}: {exc})"
        console.print(f"  ! {note}", markup=False)
        summary.errors.append(note)
        return None


#: The most released leads one run renders, at 5 to 7 s each.
RESUME_SWEEP_CAP = 40
#: `app_state` key prefix: when the sweep last failed to render a posting.
RESUME_SWEEP_FAILED_PREFIX = "resume_sweep.failed."


def _still_due(engine: Engine, row: QueueRow) -> bool:
    """Whether the owner has not acted on this lead, and it has not closed, since selection."""
    with engine.connect() as conn:
        decided = (
            set(applied_job_ids(conn)) | set(skipped_job_ids(conn))
            | set(reported_job_ids(conn)) | set(owner_holds(conn))
        )
        status = conn.execute(
            select(postings.c.status).where(postings.c.id == row.posting_id)
        ).scalar_one_or_none()
    return row.job_id not in decided and status != "closed"


def _every_lead_would_fail(exc: Exception) -> bool:
    """A projection failure of the run (bundle, template, compiler), not of one posting."""
    try:
        return isinstance(_projection_scope(exc), ProjectionAvailability)
    except AssertionError:  # in neither catalog: treated as this posting's own
        return False


def _render_released_leads(
    engine: Engine,
    settings: Settings,
    console: Console,
    *,
    projection_ctx: ProjectionRunContext | None,
    resume_path: Path,
    out_root: Path,
    day_dir: Path,
    run_id: int,
) -> tuple[ResumeSweepCounts, list[str], str | None]:
    """Render the résumé of each lead that left the review lane holding only its stub, by the
    tailor loop's own path. Returns the counts, one line per lead that failed, and the fault that
    stopped the sweep, if one did.

    Its artifacts go under a `maintenance` run of their own: under `run_id` they would count as
    leads this run delivered. This run's own deliveries are left to the next one. No ledger row is
    written: the lead is `built` already. A posting that failed before goes after every untried
    one, so one bad lead cannot take a place in every run.
    """
    with engine.connect() as conn:
        rows, missing_other = released_stubs(conn, out_root=out_root)
        rows = [row for row in rows if row.delivered_run_id != run_id]
        failed_at = {
            row.posting_id: get_state(conn, f"{RESUME_SWEEP_FAILED_PREFIX}{row.posting_id}") or ""
            for row in rows
        }
    batch = sorted(rows, key=lambda row: failed_at[row.posting_id])[:RESUME_SWEEP_CAP]
    counts = ResumeSweepCounts(
        due=len(rows), over_cap=len(rows) - len(batch), pdf_missing_other=missing_other
    )
    failures: list[str] = []
    fault: str | None = None
    if not batch:
        return counts, failures, fault

    rendered = failed = degraded = 0
    sweep_run = insert_run(engine)
    try:
        progress = StageProgress("resume sweep", len(batch), console=console)
        for row in batch:
            progress.advance(item=row.company)
            if not _still_due(engine, row):
                continue
            dest = day_dir / _slug(row.company, row.posting_id)
            projecting = False
            try:
                source, lineage = resume_path, None
                if projection_ctx is not None:
                    projecting = True
                    projected = project_for_posting(
                        projection_ctx,
                        engine,
                        settings,
                        row.posting_id,
                        out_dir=dest,
                        compile_runner=default_compile_runner(),
                    )
                    projecting = False
                    source, lineage = projected.resume_path, projected.lineage
                result = run_tailor(
                    engine,
                    settings,
                    row.posting_id,
                    resume_path=source,
                    out_dir=_ensure_dir(dest),
                    run_id=sweep_run,
                    source_lineage=lineage,
                )
            except OwnerHoldError:
                _remove_if_empty(dest)
            except (
                RenderToolMissingError, TemplateArtifactError, ResumeLoadError, PersonaError
            ) as exc:
                fault = f"stopped: {exc}"
                break
            except Exception as exc:  # noqa: BLE001 - one lead failing is not the sweep failing
                _remove_if_empty(dest)
                if projecting and _every_lead_would_fail(exc):
                    fault = f"stopped: {exc}"
                    break
                failed += 1
                failures.append(f"posting {row.posting_id}: {_oneline(str(exc))}")
                with engine.begin() as conn:
                    set_state(
                        conn,
                        f"{RESUME_SWEEP_FAILED_PREFIX}{row.posting_id}",
                        utcnow().isoformat(),
                    )
            else:
                rendered += 1
                degraded += int(result.degraded)
        progress.finish()
    finally:
        finish_run(engine, sweep_run, errors=[*failures, *([fault] if fault else [])] or None)
    return replace(counts, rendered=rendered, failed=failed, degraded=degraded), failures, fault


def _oneline(text: str) -> str:
    """Untrusted text flattened to one line for a console print and a Markdown bullet.

    Queue folder names are owner-renameable, so a newline or a control character in one would
    break the single-line alert the digest promises. Replaced rather than dropped so the length
    still reflects what was there.
    """
    return "".join(
        " " if character < " " or character == "\x7f" else character for character in text
    )


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _remove_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass  # non-empty (partial output worth keeping) or already gone


def _deliver_pending_review_lead(
    engine: Engine,
    posting: RankedPosting,
    *,
    dest: Path,
    posting_version_id: int | None,
    run_id: int,
) -> TailoredLead:
    """T43. One review-lane lead, delivered with no render: a real folder carrying a `.tex`
    stub (never a PDF), and a `resume_tailored` artifact row so the delivery queue's
    `artifacts`-rooted JOIN (`delivery_queries._delivered_select`) finds this lead at all.

    The stub file matters, not just the directory — `boardwatch verify`'s filesystem check
    (`reports/reconcile.py`) stats the artifact row's own `uri` and reports `missing_typ_file`
    if nothing is there; a directory with nothing in it would read as a genuine defect.

    The marker is `meta_json.pdf_uri` absent, which `queue._sync_locked`'s `_pdf_source`
    ALREADY reads and already handles as a named, non-fatal fact (`_NO_PDF_ARTIFACT`) rather
    than a failure — no new column, no new queue-side branch. `pending_tailor` rides beside it
    in the same `meta_json` so "never rendered by design" reads apart from "rendered and the
    file later went missing", which is `_PDF_FILE_MISSING` and means something different.
    Promotion needs no explicit clear: `_render_released_leads` writes a NEW `resume_tailored` row
    with neither key once the lead is released, and `delivered_unapplied`'s recency ordering
    (`_supersedes`) already picks the newer row as the lead's current one.
    """
    tex_path = _ensure_dir(dest) / "resume.tex"
    tex_path.write_text(
        "% pending_tailor: this review-lane lead has not been rendered.\n"
        "% A full run renders it once it is on the Apply or apply-by-hand list.\n",
        encoding="utf-8",
    )
    with engine.begin() as conn:
        record_artifact(
            conn,
            kind=TAILORED_KIND,
            uri=str(tex_path),
            posting_version_id=posting_version_id,
            media_type="text/x-tex",
            meta={"typst_pdf_built": False, "pdf_uri": None, "pending_tailor": True},
            run_id=run_id,
        )
    return TailoredLead(
        posting_id=posting.posting_id,
        company=posting.company,
        title=posting.title,
        out_dir=dest,
        pdf_built=False,
        why=posting.why,
        score=posting.score.total,
        tier=posting.tier,
        pdf_path=None,
        coverage=None,
        degraded=False,
        pending_tailor=True,
    )


def _count_evaluations(engine: Engine, run_id: int) -> int:
    from sqlalchemy import func, select

    from boardwatch.store.tables import eligibility_evaluations

    with engine.connect() as conn:
        return int(
            conn.execute(
                select(func.count())
                .select_from(eligibility_evaluations)
                .where(eligibility_evaluations.c.run_id == run_id)
            ).scalar_one()
        )
