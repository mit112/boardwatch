"""The per-run funnel artifact — PROGRAM.md §3.P0 **item 1**.

Gate P0 asks for three consecutive runs where the funnel reconciles to 100%, per-rule
abstain for EVERY rule in the catalog, and *which source produced each lead and why every
non-lead was dropped* answerable **from the artifact alone, without reading code**. That
last clause is why this module renders Markdown as well as JSON, and why every stage carries
its drops by name rather than leaving the reader to subtract two numbers.

**P0 item 3 added the two halves item 1 could not carry:** the `shortlist` stage now enters at
the ranker's own considered population, so hard-filter vetoes and everything below the `--top`
cutoff are named buckets instead of vanishing; and the per-source outcome table answers *which
source produced each lead* per board rather than only per lead.

Four properties are load-bearing and each one exists because collapsing it destroys a
signal this program is built to preserve:

  * **A stage that is not instrumented reports `None`, never 0.** Same reasoning as
    `reports/abstain.abstain_rate`: a dedup stage that has never run and a dedup stage that
    dropped nothing are opposite conditions, and 0 reads as the healthy one.
  * **A stage that balances by construction is flagged `derived`.** Either its buckets are a
    SQL partition of what entered, or one bucket is the remainder of the others. Its
    reconciliation cannot fail, so it is bookkeeping and not evidence. Only the non-derived
    stages and the cross-checks can catch a wrong number, and the artifact names which is
    which instead of presenting one uniform row of green ticks.
  * **`cache_hit_unattributed` is never folded into `cache_hit_prior_run`.** Per D-019 a
    NULL run_id means exactly one thing — the row predates attribution — and that population
    can only shrink. Folding it would erase the only evidence that no NULL leaked back in.
  * **`unique` and `assisted` are `None` per source, never 0.** Both are dedup-attribution
    quantities: `assisted` credits a source that arrived second for a posting another source
    won. boardwatch's postings are 1:1 with jobs and each belongs to exactly one company, so
    there is no second source to credit and neither is measurable until P6. Reporting 0 would
    assert "no source ever arrived second" — the naive attribution that, per job-apps'
    handover, nearly cut a working adapter.

The stored verdict vocabulary is `eligible | ineligible | uncertain`; **there is no `abstain`
verdict**. The keystone invariant's ABSTAIN persists as `uncertain`, so this module renames
it on the way out and says so, rather than silently presenting a column the schema lacks.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Literal

from boardwatch.delivery.form_questions import FormQuestionSweep
from boardwatch.lanes.base import SearchOutcome, SecondTry
from boardwatch.projection.run import ProjectionLeadOutcome
from boardwatch.rank.direct_share import (
    RANKER_STEP_COUNTER,
    DirectShareReport,
    direct_share_lines,
    direct_share_to_dict,
)
from boardwatch.rank.location_gate import TargetClass, location_target
from boardwatch.rank.tenant_assumptions import TenantAssumptionReport, tenant_assumptions_to_dict
from boardwatch.reports.abstain import AbstainReport
from boardwatch.reports.board_coverage import CoverageReport as BoardCoverageReport
from boardwatch.reports.board_coverage import (
    board_coverage_headline,
    board_coverage_table,
    board_coverage_to_dict,
)
from boardwatch.scan.board_moves import SILENT_DAYS
from boardwatch.store.buried_queries import BuriedLeads
from boardwatch.store.delivery_queries import LanePlacement
from boardwatch.store.run_funnel_queries import (
    NAMED_STALE_BOARDS,
    STALE_COMPLETE_BANDS,
    CorpusCounts,
    DedupSweep,
    LaneCaptureCounts,
    NeverCompleteBoard,
    SourceOutcome,
    StaleCompleteBoard,
    TailoredArtifactCounts,
)
from boardwatch.tailor.coverage import CoverageReport

# How many distinct missing requirement terms the coverage summary lists, most-frequent first.
_TOP_MISSING = 10

# v4 added the top-level `liveness` block (P6 item 6). It stayed 4 through two keys added inside
# blocks that already existed — D-113's `liveness.gone_after_redirect` and D-146's
# `fabrication.lane_dead`: every bump so far has signalled a new top-level SECTION, and D-113 is
# the precedent for declining one on an additive key. **Not** D-031, which declines a bump for a
# change that does not extend the artifact at all (`boardwatch verify` consumes it). Holding at 4
# was safe because no consumer reads these blocks strictly: `cli/verify_cmd.py` pulls named keys out
# of the frozen JSON and tolerates whatever else is there — no schema, no golden fixture, no
# full-dict equality on `fabrication` anywhere (D-147 R3).
#
# **v5 is the `projection` stage (P5a).** It bumps, and D-113 does not apply to it: this is not an
# additive key inside an existing block. `stages` is the artifact's spine, and a new member of it
# changes the CHAIN a reader walks — but the deciding part is that an existing value changed
# MEANING. On a `--project` run the `tailor` stage's `entered` is no longer the ranker's
# `shortlisted`; it is what projection advanced, and the `withheld_not_live` bucket moves with it.
# A consumer comparing `tailor.entered` against the shortlist across two runs would silently read a
# projection loss as a shortlist that shrank. A changed meaning is exactly what a version signals,
# where an added key is not.
#
# **The bump is GLOBAL — an authored run emits 5 too, and that is deliberate (D-225).** One emitter
# with one schema version; versioning per run type would force every consumer to handle both, for a
# field whose whole job is to say which shape it is reading. So `--project`'s "nothing changes
# without the flag" guarantee covers stages, lineage keys, lead outcomes and dispositions — not
# this field, which moves for every run. An earlier wording claimed byte-identical no-flag output
# alongside the bump; the two cannot both hold and the claim, not the bump, was the error.
#
# **v6 is the `board_coverage` section (D-274).** A new top-level SECTION, so D-113's
# declining-a-bump precedent does not reach it. Unlike v5 it changes no existing value's
# meaning: `scan` still counts what boards LISTED this run, and the new section supplies the
# denominator that section never had. It is named `board_coverage` and not `coverage`
# because this artifact already has a `coverage` key holding resume KEYWORD coverage
# (`tailor/coverage.py`) — two different measurements one word apart would mislead every
# future reader, so the collision is closed in the key name rather than in a comment.
# `null` when the load failed, never a zeroed block: see `board_coverage_to_dict`.
#
# **The `lanes` key does NOT bump it, and the ruling is deliberate.** It is an ADDITIVE key on
# the D-113 → D-147 R3 / D-148 R3 precedent, the same one D-285 applied to `SourceOutcome.stubs`.
# What v5 and v6 each bought was something this does not: v5 changed an EXISTING value's meaning
# (`tailor.entered` stopped being the ranker's `shortlisted`), and v6 supplied a denominator the
# `scan` block had been read without. `lanes` changes no existing value — `scan` still counts
# what the six providers listed, every stage's `entered`/`advanced` is untouched — and no
# consumer reads it: `cli/verify_cmd.py` pulls named keys out of the frozen JSON and tolerates
# whatever else is there, with no schema, no golden fixture and no full-dict equality anywhere.
# A run with no lane enabled emits `"lanes": []`, which is honest and costs a reader nothing.
# **`fetch_seconds`/`apply_seconds` do not bump it either**, for the same reason and one step
# further in: they are additive keys INSIDE a `lanes` entry, they change no existing value's
# meaning, and `null` means NOT MEASURED so an older artifact reads correctly as unmeasured
# rather than as a free lane.
#
# **v7 is a lead's `locations` and the hard US gate's verdict on them (D-267, shipped D-323).**
# It bumps for the v5 reason and not the v6 one: this does not add a section, it changes what a
# `leads` row IS. Until now the record the location gate produces carried no location, so the one
# gate whose failure mode is a lead the user cannot legally take left no trace in its own
# artifact — every
# "all leads US-located" claim in `METRICS.md` came from a by-hand store read inside a session
# and could not be reproduced from the artifact afterwards. `manifest.location_filter_mode` comes
# with it, because the verdicts are unreadable without it: in the default `soft` mode a `non_us`
# lead is documented behaviour, not a leak, and a reader who cannot see the mode cannot tell a
# passing gate from a disarmed one.
#
# **Instrumenting the `dedup` stage does NOT bump it, and the ruling follows the same two
# tests.** It adds no top-level section — `dedup` has been a member of `stages` since v1 — and
# it changes no existing value's MEANING: `entered`/`advanced` go from `null` to a number, which
# is the transition every nullable stage field exists to make. A consumer already has to handle
# both, because the `shortlist`, `tailor` and `projection` stages all emit nulls when the ranker
# never ran. The direct precedent is `SourceOutcome.unique`, which went from an unconditional
# `None` to a measured count when P6 landed and did not bump this field — the same quantity,
# from the same sweep, one block over. `dedup_detail` rides along as an ADDITIVE key on the
# D-113 → D-147 R3 precedent, `null` on every stage but this one.
#
# **Publishing the scan's full four-way board split does NOT bump it either**, and the closest
# precedent is `scan.fetch_cost`, which added a key to this same block and declined a bump. Both
# tests come out the same way: no new top-level section (`scan` has been here since v1), and no
# existing value changes MEANING — `boards_attempted`, `boards_complete`, `boards_failed` and
# `postings_seen` each count exactly what they counted before. What moves is that the two buckets
# `ScanSummary` always had and never published, `partial` and `unchanged`, stop being invisible,
# so the numbers a reader was already given now sum to the total instead of leaving a gap they had
# to guess at. A consumer that ignores the added keys reads every old key correctly.
#
# **T39's `scan.empty_complete_guarded` does NOT bump it either**, on the same `fetch_cost`
# precedent one paragraph up. No new top-level section — `scan` has been here since v1 — and no
# existing key changes MEANING: the guarded boards were already counted inside `boards_complete`
# before this key existed, and still are. What was invisible is WHICH of them the empty-complete
# guard fired on; a consumer that ignores the added key reads every old key correctly.
#
# **T74's `scan.throttle_retries` and `scan.throttle_exhausted` do NOT bump it either**, on the
# same `fetch_cost` / `empty_complete_guarded` precedent. No new top-level section — `scan` has
# been here since v1 — and no existing key changes MEANING: a board that abandoned a request to a
# throttle was already counted in `boards_partial` before these keys existed, and still is. What
# was invisible is that the reason was a throttle and WHICH boards it hit; a consumer that
# ignores the added keys reads every old key correctly.
#
# **D-498's `shortlist.hidden_lane_copy` does NOT bump it either**, on the same two tests. No new
# top-level section — `shortlist` has been here since v1 — and no existing key changes MEANING:
# `considered` counts what it always counted, and `advanced` still means "what the ranker
# surfaced". What is new is a reason it can be smaller, and it is published as its own `Drop` in
# the same stage rather than folded into a neighbour, so the reconciliation identity a consumer
# checks still adds up from keys it can read.
#
# **D-654's `shortlist.hidden_requisition_twin` does NOT bump it either**, on D-498's precedent just
# above: a new reason `advanced` can be smaller, published as its own `Drop` in the same stage, so
# the reconciliation identity a consumer checks still adds up from keys it can read. T451's
# `shortlist.hidden_application_limit`, T452's `shortlist.hidden_dormant_board` and
# `shortlist.hidden_shared_ad` are the same case.
#
# **T117's `scan.watched_never_complete` does NOT bump it either**, on the same `fetch_cost` /
# `empty_complete_guarded` precedent. No new top-level section — `scan` has been here since v1 —
# and no existing key changes MEANING: the four board buckets still count THIS RUN's attempts,
# and the new key is a standing cohort that is explicitly not a subset of them. A funnel written
# before this simply lacks the key, which reads as "not measured" rather than as an empty
# population — the same absent-not-zero direction the block uses throughout.
#
# **T126's `scan.watched_stale_complete` does NOT bump it either**, for exactly T117's reason one
# paragraph up: same section, no existing key changes meaning, and an absent key reads as "not
# measured". The two cohorts are disjoint by construction — that one requires no `complete` row
# in the board's history, this one requires at least one — so neither is a subset of the other
# and no consumer's arithmetic over the older key moves.
#
# **v8 is T60's two terminal states, and it bumps for the v5 reason rather than the v6 one.** It
# adds no top-level section — `gate_rejected` and `routed_to_review_lane` are drop reasons inside
# the `projection` and `tailor` stages, which have been in `stages` since v5 and v1 — but on a
# projected run `tailor.entered` changes MEANING again: it is no longer what projection advanced,
# it is that plus the review-lane leads that never entered projection. A consumer comparing
# `tailor.entered` against `projection.advanced` across two runs would read T43's lane split as
# leads appearing from nowhere. `projected_leads.in_memory` changes meaning with it (the apply
# lane, not every delivered lead). A changed meaning is exactly what this field signals.
# **T107's gate coverage counters do NOT bump it**, on the D-113 → `scan.fetch_cost` precedent.
# No new top-level section — `gate` has been here since T42 — and no existing key changes
# MEANING: `judged` still counts persisted verdicts, `failed_open_batches` still counts BATCHES.
# What was invisible is the denominator those numbers were always read against. A funnel written
# before this exists simply lacks the keys, which is the ABSENT-not-zero direction this block
# already uses for `instrumented: false`: a pre-instrumentation run must not read as a run with
# zero missing items.
#
# **T110's `apply_lane` section does NOT bump it**, on T96's `form_questions` precedent — the
# other top-level section added since v8 and the closest case there is. Both tests come out the
# same way. It is a NEW section, but the bump v6 earned was for a section that supplied a
# denominator an EXISTING block had been read without, and this supplies none: every stage keeps
# its own `entered`/`advanced`, and `pdf.entered` in particular keeps meaning exactly what it
# meant — the leads that attempted a render. What is new is a SECOND cohort beside it, read after
# the form sweep rather than before the tailor loop, and `METRICS.md` moving B8's volume half onto
# it is a change to which key that document reads, not to what any key says. A funnel written
# before this simply lacks the section, which reads as `instrumented: false` rather than as a run
# that placed nothing — the absent-not-zero direction this block uses throughout.
#
# **T111's `manifest.routing_hash` does NOT bump it either**, on the `scan.fetch_cost` /
# `empty_complete_guarded` precedent: an additive key inside a block that has been here since v1,
# changing no existing key's MEANING. `config_hash` covers exactly what it always covered, and
# the new value is folded into none of the five beside it — that is the point of it. A funnel
# written before this lacks the key, which reads as `null` and means "this run recorded no
# routing fingerprint", not "this run routed by default".
#
# **T151's `gate.readings_absent` does NOT bump it either**, on that same `scan.fetch_cost` /
# `routing_hash` precedent: an additive key inside the `gate` block, which has carried counters
# since it was introduced, and it changes no existing key's meaning. `seniority_unreadable`
# beside it keeps counting what it always counted — answers the JUDGE returned that could not be
# read — while this counts stored rows the READ could not find, which is a different failure with
# a different cause. A funnel written before this lacks the key, which reads as `null` and means
# "this run did not measure gate-reading staleness", not "this run found none".
#
# **T223's `gate.seniority_skipped` does NOT bump it either**, on that same precedent: an additive
# key inside the `gate` block beside the three-way `seniority_*` split, changing none of their
# meanings — each still counts what it counted, and a `skipped` verdict was in none of them. A
# funnel written before this lacks the key, which reads as `null`: not measured, not zero.
#
# **T113's four `gate.refresh_*` keys do NOT bump it either**, on the same precedent: additive keys
# inside the `gate` block, changing no existing key's meaning. `candidates`/`sent` beside them keep
# counting the SLATE; the refresh is counted apart because its leads were never on it. With the
# budget at 0 the three counts are `null` — the refresh was not armed, which is not the same fact as
# a refresh that found nothing stale — and a funnel written before this lacks all four.
#
# **T137's `identity_drift` and `provenance` do NOT bump it**, on T110's `apply_lane` precedent:
# two new top-level keys, neither supplying a denominator an existing block was read without, and
# neither changing what any existing key MEANS — `manifest` publishes exactly the six values it
# published before, from the same functions. A funnel written before this lacks both, which reads
# as `null`: drift NOT MEASURED and provenance NOT RECORDED, never "stable" or "no code".
#
# **T185's `tenant_assumptions` does NOT bump it either**, on that same T137 / T110 precedent: a
# new top-level key that supplies no denominator an existing block was read without, and changes
# no existing key's MEANING — the shortlist stage's drops and the lane split count exactly what
# they did. A funnel written before it lacks the key, which reads as `null`: NOT MEASURED.
#
# **T191's lane cross-checks do NOT bump it either.** They are more ENTRIES in the existing
# `cross_checks` list, each in the unchanged `{name, in_memory, from_store, agrees, note}` shape,
# and `LaneReport.snapshots` is not emitted in the `lanes` block. `reconciles` keeps its meaning
# (every cross-check agrees); there are just more of them. `cli/verify_cmd.py` reads cross-checks
# by name, so new names are invisible to it.
#
# **T188's `lanes[].not_attemptable` and `tenant_assumptions.lanes` do NOT bump it either**, on the
# same precedent: additive keys that change no existing key's meaning. A funnel written before them
# lacks both, which reads as `null`: NOT MEASURED. T188b's `lanes[].not_attempted` likewise, and
# T492's `lanes[].skipped`, which splits `counts.not_attemptable` by cause and moves no count.
#
# **T220's `lanes[].counts.dangling_group_link` does NOT bump it either**, on that same precedent:
# one more key inside `counts`, carried there like every other `AcquisitionOutcome`. `attempted`
# keeps its meaning, the records tallied, because the member counts source GROUPS and is excluded
# from it; that exclusion also keeps it off `is_silent_outage`'s attempt side. It is 0 for every
# lane but `jobapps`. A funnel written before it lacks the key, which reads as NOT MEASURED,
# never as zero broken links.
#
# **T238's `lanes[].counts.unreadable_group` does NOT bump it either**, on the T220 argument
# exactly: one more key inside `counts`, a GROUP count excluded from `attempted` (`_GROUP_UNIT`),
# so `attempted` and `is_silent_outage` keep their meanings. It is 0 for every lane but `jobapps`,
# and absent from an older funnel, which reads as NOT MEASURED. T238's other change -- a dangling
# posting-FOLDER link now counted in `not_attemptable` -- adds no key and moves no meaning: that
# member already counts records the lane saw and could not read.
#
# **v9 is a lead's `location_class` read against the run's `target_countries` (T204).** It bumps
# for the v5 reason: an existing key changed MEANING. Since T186 (D-583) the hard location gate
# asks "is this posting in the tenant's target countries", while `location_class` went on
# answering "is it in the US" — so for a tenant targeting another country every lead carried a
# verdict from a question the run never asked. The values move from `us`/`non_us`/`unknown` to
# the gate's own `in_target`/`out_of_target`/`unknown`, plus `abstain` where the gate is INERT
# (no declared targets, or a target with no shipped pack), which is never folded into `unknown`.
# `manifest.target_countries` comes with it, because the classes are unreadable without the set
# they were read against; `null` means the funnel was built without one, and reads `abstain`.
#
# **The `buried` section does NOT bump it**, on T110's `apply_lane` precedent: a new top-level key
# that supplies no denominator an existing block was read without and changes no existing key's
# MEANING. It is a standing population read beside the funnel, never a drop inside it, and it sits
# in no reconciliation identity. A funnel written before it lacks the key, which reads as `null`:
# NOT MEASURED, never zero buried leads.
#
# **The `direct_share` section does NOT bump it either** (D-683), on that same precedent: a new
# top-level key and more entries in `cross_checks` (named `direct_share:<step>`), neither changing
# what an existing key MEANS. A funnel written before it lacks the key, which reads as `null`: NOT
# MEASURED. A run with `slate_direct_share` at 0 carries `{"instrumented": false, "state": "off"}`,
# never a block of zeros.
#
# **T317's `store_size` section does NOT bump it either**, on that same `buried` / `direct_share`
# precedent: a new top-level key that supplies no denominator and changes no existing key's
# MEANING. It is the store file's size on disk when the funnel was assembled, read by `os.stat`.
# A funnel written before it lacks the key, which reads as `null`: NOT RECORDED, never 0 bytes.
#
# **T354e's `scan.pending_details` does NOT bump it either**, on the `fetch_cost` /
# `empty_complete_guarded` precedent: an additive key inside the `scan` block, which has
# been here since v1, changing no existing key's MEANING — every board bucket and
# `postings_seen` count exactly what they counted before. It is a standing population
# beside the board counts, never a subset of them: a pending record is not a posting,
# so nothing here enters the `boards_reconciled` identity. A funnel written before it
# lacks the key, which reads as `null`: NOT MEASURED, never "no pending work".
ARTIFACT_VERSION = 9

#: A lead's location class: the gate's `TargetClass`, or `abstain` where the gate cannot decide.
LeadLocationClass = TargetClass | Literal["abstain"]

# The stored verdict that carries the keystone invariant's ABSTAIN. Named here once so the
# rename is visible rather than scattered through the renderers as a string literal.
STORED_ABSTAIN_VERDICT = "uncertain"


@dataclass(frozen=True)
class Drop:
    """A named reason postings left the funnel at a stage, and how many did."""

    reason: str
    count: int
    note: str = ""


@dataclass(frozen=True)
class Stage:
    """One funnel edge: what entered, what advanced, and every reason for the difference."""

    name: str
    entered: int | None
    advanced: int | None
    drops: tuple[Drop, ...] = ()
    note: str = ""
    # True when one drop bucket is the remainder of the others, so `reconciled` holds by
    # construction. Recorded so a reader never mistakes arithmetic for verification.
    derived: bool = False
    # B5 — present ONLY on the `shortlist` stage: `{judged, handled, applied, duplicate, dead,
    # unexplained}`, run-scoped. A diagnostic for the zero-output guard, not a drop: it is not
    # summed into `dropped`/`reconciled` above. None on every other stage.
    run_scoped_attribution: dict[str, int] | None = None
    # P6 — present ONLY on the `dedup` stage. `suppressing_*` describe what the suppressing
    # kinds' keys collide on; `candidate_redundant_*` are the audit-only kinds' UPPER BOUNDS
    # (D-327), which span genuinely different jobs and suppress nothing. Not a drop and never
    # summed into `dropped`/`reconciled`: folding a bound into a count is exactly what this
    # artifact refuses to do. None on every other stage.
    dedup_detail: dict[str, int] | None = None

    @property
    def instrumented(self) -> bool:
        return self.entered is not None and self.advanced is not None

    @property
    def dropped(self) -> int:
        return sum(drop.count for drop in self.drops)

    @property
    def reconciled(self) -> bool | None:
        """None when the stage is not instrumented — an uncomputable identity is not a pass."""
        if not self.instrumented:
            return None
        assert self.entered is not None and self.advanced is not None  # narrowed by instrumented
        return self.entered == self.advanced + self.dropped


@dataclass(frozen=True)
class CrossCheck:
    """The same quantity counted twice, by paths that share no code.

    `CLAUDE.md`: a component's self-report is not verification. `in_memory` is what the
    pipeline believed it did; `from_store` is what the database says on a read that never
    touched the pipeline's objects. Disagreement is recorded, never resolved by preferring
    one — the artifact's job is to make the disagreement visible.
    """

    name: str
    in_memory: int
    from_store: int
    note: str = ""

    @property
    def agrees(self) -> bool:
        return self.in_memory == self.from_store


@dataclass(frozen=True)
class SourceTotal:
    """A funnel total re-swept per board, and the funnel's own figure for it.

    Distinct from `CrossCheck`, whose two numbers are pipeline-memory vs store. Both numbers
    here come from the store; what has to differ for the comparison to be worth anything is the
    SHAPE of the two counts.

    Only one total qualifies, and a second one was deleted for failing this test (D-028). A
    per-board `eligible` total grouped the very same subquery the verdict stage counts, by a
    NOT NULL foreign key, joined on a primary key — so it agreed for every possible database
    state. Grouping the same query differently is not "counting through a different path".

    `leads` qualifies because its two sides are shaped differently: a row count of artifacts
    against a distinct-posting count resolved through `posting_versions`. Neither way it can
    disagree is reachable through today's tailor path, so it is a guard against a future
    writer, not live evidence — and it says so rather than claiming more.
    """

    name: str
    funnel: int
    per_source: int
    note: str = ""

    @property
    def agrees(self) -> bool:
        return self.funnel == self.per_source


@dataclass(frozen=True)
class Lead:
    """One tailored lead, the board it came from, and where the posting says it is.

    The provenance fields are what make Gate P0's *"which source produced each lead"*
    answerable from the artifact alone. `locations` is the same clause for the hard US
    location gate (D-267, shipped D-323): it is the gate's own input, so a reader holding only
    this file can re-derive the verdict instead of taking `location_class` on trust.

    **`locations` is `None`, never `()`, when the posting names no place.** The column is
    nullable, an empty list and a list of blank strings all mean the same thing — the board
    published no location — and `()` would serialise to `[]`, which asserts the board published
    a list and it was empty. Those are different claims about the same posting, and this
    program keeps them apart everywhere (`delivery_queries._posted_days` returns `None` rather
    than `0` for exactly this reason). The one case `None` does NOT separate is a lead whose
    posting row could not be resolved at all; that lead's `provider`/`board_slug`/
    `company_source` all read `"unknown"`, which is how a reader tells the two apart.
    """

    posting_id: int
    title: str
    company: str
    provider: str
    board_slug: str
    company_source: str
    out_dir: str
    pdf_built: bool
    locations: tuple[str, ...] | None
    # T43. True for a review-lane lead delivered with no PDF by design — the tailor loop never
    # attempted it. B2 ("leads with a compiled résumé PDF — 100%", D-477) is read over
    # apply-lane leads only, so the `pdf` stage below excludes these from its denominator; a
    # normal, pre-T43 artifact carries `False` on every lead, which is the old behaviour.
    pending_tailor: bool = False

    def location_class(self, target_countries: Sequence[str] | None) -> LeadLocationClass:
        """The hard gate's own verdict for the run's target countries — not a second copy.

        DERIVED rather than stored so the pair in the artifact cannot disagree: a stored class
        beside stored locations is two facts that can drift, and a lead labelled in-target over
        an address outside the targets is worse than no label at all. A posting naming no place
        is `unknown`, which is what the gate FAIL-OPENS on (never silently delete a real role,
        owner's ruling) — and reporting it is the point: `unknown` is not `in_target`. Where the
        gate abstains (T204: no targets recorded or declared, or a target with no pack) the lead
        reads `abstain`, never a location verdict the gate did not give.
        """
        verdict = location_target(target_countries or ()).classify(self.locations or ())
        return "abstain" if verdict is None else verdict


@dataclass(frozen=True)
class ShortlistCounts:
    """The ranker's population accounting: every exit it has, counted where it happens.

    `considered` is the row count the ranker fetched, measured independently of the loop that
    produces everything else. That is what makes `considered == shortlisted + every drop` a
    falsifiable identity rather than bookkeeping — it breaks if a `continue` is ever added
    without a counter, which is the only realistic way the ranker starts losing postings again.

    This is the stage that closes Gate P0's *"why every non-lead was dropped"* clause. Before
    P0 item 3 the ranker reported only `hidden_ineligible` and `hidden_non_swe`, so hard-filter
    vetoes and everything below the `--top` cutoff landed in no bucket at all — **15,959 of
    19,262 open postings** on this session's run 6, of which 11,517 were hard-filter vetoes and
    4,442 were below the cutoff.
    """

    considered: int
    shortlisted: int
    hidden_hard_filter: int = 0
    hidden_non_swe: int = 0
    hidden_ineligible: int = 0
    hidden_below_cutoff: int = 0
    skipped_not_new: int = 0
    # P6 slice 1. Only `exact_quad` reaches this counter, and only when identities are
    # complete — a partial backfill suppresses nothing, so 0 here can mean either "no
    # duplicates" or "not backfilled". `unique` in the per-source table distinguishes them.
    hidden_duplicate: int = 0
    # D-345, the delivery slate cap: leads that cleared every filter and were inside the rank
    # cutoff, displaced only because a byte-identical JD from the same company and title already
    # held a slot — on THIS RUN's slate or already in the owner's QUEUE (D-439). The two drain
    # differently: the first on the next run, the second when the owner applies to or skips the
    # lead they already have. Never folded into `hidden_duplicate` — that one asserts the dedup
    # subsystem elected a survivor, a claim this cap deliberately does not make. Not gated on
    # identity completeness, so 0 here means 0. Equals the number of slots the cap freed and
    # refilled, because a capped row never increments the ranker's `kept`.
    hidden_slate_cap: int = 0
    # The half of `hidden_slate_cap` blocked by a lead ALREADY IN THE QUEUE, not by one this run
    # delivered. **A subset, not a bucket** — reported like `handled_this_run`, never added to
    # the identity. D-439 gave the parent counter two drain conditions and this is what tells
    # them apart across runs: this rising while the parent holds means the queue is not being
    # drained, which the parent alone cannot show.
    slate_cap_standing: int = 0
    # T73, the delivery CLUSTER cap: leads that cleared every filter and were inside the rank
    # cutoff, displaced only because `top_cmd.CLUSTER_CAP_PER_KEY` leads for the same company,
    # normalized title and canonical location already held slots on this run's slate. A genuine
    # DROP and part of the identity above.
    #
    # **Never folded into `hidden_slate_cap`, and the difference is what the reader acts on.**
    # That bucket says a BYTE-IDENTICAL JD is already in front of the owner, so the withheld
    # copy is redundant; this one says only that one role at one place had taken its slots, and
    # a third opening there may well be worth seeing. The ranker's exact-key cap `continue`s
    # first, so a row caught by both is attributed to it and never counted twice. Not gated on
    # identity completeness, so 0 here means 0, and no identity claim is made — the
    # `company_title_location` SUPPRESSOR was refused (D-295); this defers instead, and the
    # deferral ends on the next run because no `seen` row is written.
    hidden_cluster_cap: int = 0
    # D-498 rule (a): a LANE copy of a job whose employer-board copy is in the same `cross_host`
    # group and is either on this slate or standing in the owner's queue. A genuine DROP and part
    # of the identity above.
    #
    # **Never folded into `hidden_duplicate`.** That one asserts the dedup subsystem elected a
    # survivor under a suppressing identity kind; `cross_host` suppresses nothing (§3.1) and this
    # makes no identity claim — it says only that the employer's own rendering of this job is
    # already in front of the owner. Not gated on identity completeness, so 0 here means 0.
    hidden_lane_copy: int = 0
    # D-654: the same EMPLOYER REQUISITION as a posting delivered or applied to, or as one
    # already on this slate. A genuine DROP and part of the identity above, never folded into
    # `hidden_duplicate` or `hidden_lane_copy`. Not gated on identity completeness, so 0 means 0.
    # T514: also a lane copy of a requisition whose open board postings all read `ineligible`.
    hidden_requisition_twin: int = 0
    # T451: the job's own text limits applications to its employer, and every place is taken by an
    # application or a waiting lead. A DROP and part of the identity above.
    hidden_application_limit: int = 0
    # An aggregator ad whose text is under many employer names (`store/shared_ads.py`). A DROP and
    # part of the identity above.
    hidden_shared_ad: int = 0
    # T452: an old job on a board that has posted nothing for `dormant_board_days`. A DROP and part
    # of the identity above.
    hidden_dormant_board: int = 0
    # P6 slice 2: suppressed by a live ledger disposition — already built, already refused, or
    # surfaced recently enough to still be inside its `seen` TTL. Unlike `hidden_duplicate` this
    # is NOT gated on identity completeness, so 0 here means 0: no job the ranker considered
    # carried a live disposition.
    hidden_handled: int = 0
    # P6 item 5: the job already carries a SUBMITTED application, so the operator has acted on
    # this lead outside the program. Not gated on identity completeness either, and unlike
    # `hidden_handled` it is released by nothing the program does on its own — no TTL, no policy
    # stamp — only by `track status <id> withdrawn`.
    hidden_applied: int = 0
    # D-246: the title names a seniority band above the operator's `target_seniority_band`. A
    # genuine DROP and part of the identity above. Drained by `top --include-over-seniority`.
    hidden_over_seniority: int = 0
    # Neither the title nor the body carried any recognised signal: the role gate abstained
    # (`uncertain`) AND there was a body AND its taxonomy extraction ran and recognised exactly
    # zero terms. A genuine DROP and part of the identity above, in the same shape as
    # `hidden_over_seniority`. Drained by `top --include-zero-signal`.
    hidden_zero_signal: int = 0
    # The zero-signal rule's abstain rate: `uncertain`-titled postings whose body signal could
    # not be READ at all — no extraction row at the current taxonomy version, or an empty JD
    # body. REPORTED, NEVER DROPPED, and deliberately NOT part of the identity above — these
    # postings are inside `shortlisted` already, so a `Drop` for them would subtract them twice.
    # Reported the same WAY `uncertain_band` is, and not only for the same reason: it is
    # appended to the shortlist stage's `note`, which is the only place it reaches the durable
    # artifact. Without that, `zero_signal_uncertain: 0` could not be told apart from a gate
    # that never got the input it reads — and that ambiguity is the only reason this counter
    # exists, so a value that never leaves memory would defeat it.
    signal_unmeasured: int = 0
    # The role gate's abstain rate (P2 item 8): postings it could not classify because the user
    # has no role taxonomy. REPORTED, NEVER DROPPED, for exactly the reasons `signal_unmeasured`
    # gives, and appended to the shortlist `note` the same way.
    role_unmeasured: int = 0
    # The part of `hidden_below_cutoff` the run's post-gate cut added: leads ranked, liveness-
    # checked and (gate armed) judged, then cut at the delivered slate because `gate.depth` or
    # `slate_ceiling` ranked deeper than it. REPORTED, NEVER DROPPED — they are already inside
    # `capped_by_top_n`. The gate block carries the same number, but only when the gate is armed.
    beyond_slate: int = 0
    # D-246, the seniority gate's abstain rate: a level token it could not resolve, because no
    # scheme is bound for the company or the rung falls outside the bound one. REPORTED, NEVER
    # DROPPED, and deliberately NOT part of the identity above — these postings are inside
    # `shortlisted` already, so a `Drop` for them would subtract them twice and the stage would
    # stop reconciling. The keystone invariant wants the abstain rate as a number, not silence.
    uncertain_band: int = 0
    # D-246: titles carrying SOME seniority signal while the gate was inert
    # (`target_seniority_band: any`). The gate short-circuits before parsing there, so the two
    # counters above are structurally 0 and 'inert' is otherwise indistinguishable from
    # 'nothing to gate'. Reported, not dropped, for the same reason as `uncertain_band`.
    band_tokens_seen_while_inert: int = 0
    # B5 — run-scoped twins of four of the buckets above, restricted to postings THIS run
    # judged (`eligible`/`uncertain`, run_id-attributed). Diagnostics for the zero-output guard,
    # surfaced additively in the funnel (no `artifact_version` bump, D-285 precedent) and
    # deliberately NOT part of the `considered == Σ drops` identity above.
    judged_this_run: int = 0
    handled_this_run: int = 0
    applied_this_run: int = 0
    duplicate_this_run: int = 0
    dead_this_run: int = 0


@dataclass(frozen=True)
class RunManifest:
    """P0 item 4: the versioned identity a run ran under, so two runs can be compared for
    reproducibility from the artifact alone.

    Five of the six fields are REUSED, not rebuilt (see `reports/manifest.py`): the code
    fingerprint is `engine_version()`, `rules_hash` covers `{catalog_version, source, policy}`,
    `profile_facts_hash` is the eligibility `profile_hash`, and start/end + `status` come off
    the `runs` row. `config_hash` and `profile_row_hash` are the two genuinely-new hashes.

    `routing_hash` (T111) is a SIXTH value beside those five and is folded into none of them.
    Every hash above it answers "which postings became leads"; it answers "which LANE did a lead
    land in", which nothing else here could see — flipping `gate.seniority_hold` leaves all five
    byte-identical. It is `None` on a funnel built without one, never `""`, so a reader can tell
    an artifact that predates it from a run that computed one. It is deliberately NOT part of
    `policy_version`: a routing change must reopen no permanent disposition.

    The hashes that depend on a profile are `None` on a run with no profile — the same run that
    reports the whole corpus as `no_current_evaluation`. `code_fingerprint`, `config_hash` and
    `status` are always present.

    `location_filter_mode` is the one setting reported in PLAIN TEXT as well as inside
    `config_hash` (D-323). It is not a second hash and it is not redundant: it is what makes
    each lead's `location_class` readable. `soft` means the hard location gate never ran, so an
    `out_of_target` lead is the documented behaviour rather than a leak; `hard` means the run
    claims every lead is `in_target`, `unknown` or `abstain`. Without it a reader has a column
    of verdicts and no way to know which claim the run was making — and re-deriving the mode
    from `config_hash` is not possible, that being what a hash is for.
    """

    code_fingerprint: str
    config_hash: str
    profile_facts_hash: str | None
    profile_row_hash: str | None
    rules_hash: str | None
    status: str
    location_filter_mode: str
    routing_hash: str | None = None
    # T204. The profile's `target_countries` as the run read them, in plain text for the reason
    # `location_filter_mode` is: each lead's `location_class` is read against this set and is a
    # verdict with no question attached without it. `None` is a funnel built without one.
    target_countries: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RunIdentity:
    """T137. The six values `RunManifest` publishes as the run's identity, read at ONE moment.

    The manifest is read as the run FINISHES, while the ranker, the judge and the ledger stamp
    read the same inputs earlier — so a profile, rules or catalog edit landing mid-run makes them
    describe different versions under a manifest that claims one. `run_pipeline` reads this once
    before ranking and the funnel reads it again for the manifest, both through
    `funnel_writer.manifest_identity`, so the two readings can differ only because an input
    moved, never because two computations disagree.
    """

    code_fingerprint: str
    config_hash: str
    profile_facts_hash: str | None
    profile_row_hash: str | None
    rules_hash: str | None
    routing_hash: str


def identity_drift(start: RunIdentity, end: RunIdentity) -> tuple[str, ...]:
    """The names of the fields whose value moved between two readings, in field order.

    Per field rather than one boolean: which input moved is the first thing a reader needs, and a
    profile edit and a rules edit are different questions about the run.
    """
    return tuple(
        item.name
        for item in fields(RunIdentity)
        if getattr(start, item.name) != getattr(end, item.name)
    )


@dataclass(frozen=True)
class CodeProvenance:
    """The git commit of the checkout the running `boardwatch` package was imported from."""

    commit: str
    # `git status --porcelain` printed anything, untracked files included: the code that ran
    # may not be the code at `commit`.
    dirty: bool


@dataclass(frozen=True)
class ExecutionProvenance:
    """T137. How the run was EXECUTED, which the manifest's six hashes cannot see.

    Folded into NO hash — not `policy_version`, `config_hash` or `routing_hash` — and that is the
    point rather than a gap: a permanent disposition must never reopen because a lane was armed,
    the fleet grew or the checkout moved (D-524 keeps routing separate for the same reason). What
    it buys is that two runs with byte-identical manifests stop reading as the same execution.
    """

    # `None` when the package root is not a git checkout (a wheel install) or git failed —
    # never a guess.
    code: CodeProvenance | None
    # `final_gate.gate_engine_version()`: the judge's policy and prompt, which re-key gate rows
    # and are reachable from no manifest value.
    gate_engine_version: str
    # As the run read them from `settings`. `gate_effort` is `None` when no `--effort` is passed.
    gate_model: str
    gate_effort: str | None
    # `settings.lanes_enabled`, in order.
    lanes: tuple[str, ...]
    # Watched companies when the run's identity was first read, and the boards the scan
    # attempted — 0 on a `--no-scan` run, which attempted none.
    watched_companies: int
    boards_attempted: int
    # The command's own flags. `liveness_prober` is whether one was SUPPLIED, not what it found.
    skip_scan: bool
    project: bool
    liveness_prober: bool
    top_n: int


def provenance_to_dict(provenance: ExecutionProvenance | None) -> dict[str, object] | None:
    """`None` when nothing was recorded — a funnel built outside a pipeline run, or a capture that
    failed — rather than a block of defaults that would name code and flags nobody read."""
    if provenance is None:
        return None
    code = provenance.code
    return {
        "code": None if code is None else {"commit": code.commit, "dirty": code.dirty},
        "gate": {
            "engine_version": provenance.gate_engine_version,
            "model": provenance.gate_model,
            "effort": provenance.gate_effort,
        },
        "lanes": list(provenance.lanes),
        "fleet": {
            "watched_companies": provenance.watched_companies,
            "boards_attempted": provenance.boards_attempted,
        },
        "flags": {
            "skip_scan": provenance.skip_scan,
            "project": provenance.project,
            "liveness_prober": provenance.liveness_prober,
            "top_n": provenance.top_n,
        },
    }


def _identity_drift_lines(drift: tuple[str, ...] | None) -> list[str]:
    """Nothing on a stable run, so its manifest section reads exactly as it did before T137."""
    if drift is None:
        return [
            "*Identity drift: NOT MEASURED — the hashes below are one reading, taken as the run "
            "finished.*",
            "",
        ]
    if not drift:
        return []
    moved = ", ".join(f"`{name}`" for name in drift)
    return [
        f"**This run's identity DRIFTED mid-run: {moved} moved between the reading taken before "
        "ranking and the one below. The hashes below are the END reading, so they are NOT the "
        "identity of the whole run.**",
        "",
    ]


def _provenance_lines(provenance: ExecutionProvenance | None) -> list[str]:
    lines = ["## Execution provenance", ""]
    if provenance is None:
        return [
            *lines,
            "not recorded — a funnel built outside a pipeline run, or the capture failed.",
            "",
        ]
    code = provenance.code
    return [
        *lines,
        "*How this run was EXECUTED. Folded into no hash above, so nothing here can reopen a "
        "disposition — and two runs whose hashes all agree can still differ here.*",
        "",
        "| field | value |",
        "|---|---|",
        "| code | "
        + (
            "not a git checkout, or git failed"
            if code is None
            else f"{code.commit}{' (dirty tree)' if code.dirty else ''}"
        )
        + " |",
        f"| gate engine version | {provenance.gate_engine_version} |",
        f"| gate model | {provenance.gate_model} |",
        f"| gate effort | {provenance.gate_effort or 'CLI default'} |",
        f"| lanes | {', '.join(provenance.lanes) or 'none'} |",
        f"| watched companies | {provenance.watched_companies} |",
        f"| boards attempted | {provenance.boards_attempted} |",
        f"| flags | skip_scan={provenance.skip_scan}, project={provenance.project}, "
        f"liveness prober={provenance.liveness_prober}, top_n={provenance.top_n} |",
        "",
    ]


@dataclass(frozen=True)
class StubRate:
    """P0 item 6: the fraction of the corpus whose JD body is empty, reported every run.

    A stub is a posting the fetcher could not give a body for. §6 correction 4: this is a
    pathology of HTML scraping, and boardwatch reads structured ATS JSON, so the number should
    stay near zero — it is cheap insurance that fires visibly if a non-API source ever makes it
    non-trivial, at which point the recovery chain gets built with evidence rather than on spec.
    """

    open_postings: int
    stubs: int

    @property
    def rate(self) -> float | None:
        """None over an empty corpus — a rate over zero rows is undefined, not 0%."""
        return None if self.open_postings == 0 else self.stubs / self.open_postings


@dataclass(frozen=True)
class LivenessCheck:
    """P6 item 6: what the re-fetch found about the shortlist, reported every run.

    `checked is None` means the shortlist was NOT probed — no prober was supplied — and is
    deliberately distinct from `checked=0` (probed an empty shortlist) and from `dead=0` (probed
    and everything was live). Reporting an unprobed run as "0 dead" would assert a measurement
    nobody took, which is the D-022/D-023 rule this artifact applies everywhere else.

    `unknown` is reported next to `dead` rather than folded into `alive`, because it is the
    number that says how much of the check is actually working: a run where every posting came
    back `unknown` has a fail-open probe telling you nothing, and looks identical to a healthy
    run if you only read `dead`.

    `gone_after_redirect` is a **subset of `unknown`**, not a fourth partition member — `alive`
    still subtracts only `dead` and `unknown`. It is emitted because it is the one bucket that
    can disarm the check without any other number moving: if an ATS begins fronting expired
    requisitions with `301 → 404`, every genuine gone posting is forgiven, `dead` sits at 0
    forever, and the run looks exactly like one where every probe timed out.
    """

    checked: int | None
    dead: int | None
    unknown: int | None
    gone_after_redirect: int | None = None
    # D-665: what `strike_from_shortlist` wrote. Not `dead` under another name: a watched row is
    # dead and never struck, and a row inside its TTL is dead and not struck today.
    struck: int | None = None
    closed: int | None = None
    strikes_cleared: int | None = None
    # T453: live leads the rules rejected on the text their page carries today (a subset of
    # `alive`), and the same among the death probe's pages, which were on no shortlist.
    rejected_by_live_text: int | None = None
    swept_by_live_text: int | None = None

    @property
    def instrumented(self) -> bool:
        return self.checked is not None

    @property
    def alive(self) -> int | None:
        if self.checked is None or self.dead is None or self.unknown is None:
            return None
        return self.checked - self.dead - self.unknown


#: The artifact keeps the costliest death-probe rows only; the rest are summed into `other`, so
#: the rows still reconcile to what the sweep asked.
DEATH_PROBE_COST_ROWS = 20


@dataclass(frozen=True)
class DeathProbeCost:
    """T344: what one (kind, host) of the death-probe sweep cost and what it found.

    `kind` is `url` (a posting's own URL), `linkedin_guest` (a LinkedIn job view asked through the
    guest endpoint), `indeed` (an ad asked by key, a hundred a request) or `listing` (a company's
    list endpoint). `host` is the host that answered for
    the first two (`politeness.host_key`, the key the Fetcher paces on) and the provider for
    `listing`. `seconds` is time inside the prober calls, pacing waits included. Hosts are asked
    side by side, so the rows add up to more than the sweep took. The unit of `asked` is the posting
    and, for `listing`, the COMPANY; `gone`/`alive`/`unknown`/`closed` count
    postings on all three (for `listing`: rows absent, present and unknown in the list).
    """

    kind: str
    host: str
    asked: int
    seconds: float
    gone: int
    alive: int
    unknown: int
    closed: int
    #: Each closing signal and how many of `gone` it struck, most first (D-754). Read by the
    #: mass-death alert to name what struck; not in the funnel artifact.
    gone_signals: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class BesideScan:
    """D-846: LinkedIn pages asked while the scan ran. `taken` of the `asked` were settled by the
    sweep; the rest went unused. `seconds` is what the taken ones cost, which `cost` counts too and
    the `death_probe` stage did not wait for. `left_due` pages the sweep chose and did not ask: the
    scan had ended and no lead holds the job (D-852)."""

    asked: int
    taken: int
    seconds: float
    left_due: int


@dataclass(frozen=True)
class DeathProbeReport:
    """D-325: what the measured-death sweep did to the postings the scanner cannot reach.

    A SEPARATE section from `liveness`, not more keys inside it, because it is a different
    measurement over a different population with a different consequence. `liveness` probes the
    SHORTLIST and closes only through its strike counts (D-665); this probes open postings under
    `companies.watched = 0` and
    CLOSES the ones proven gone twice. Sharing a block would invite a reader to add `checked`
    and `attempted` into one probe count, which would be two questions summed.

    **T89 split it in two, because the sweep now has two mechanisms with different probe
    units.** `due`/`unprobeable`/`attempted`/`budget_refused`/`gone`/`unknown`/`alive` are the
    URL path's, whose unit is the POSTING; `companies_*` and `listing_*` are the ATS list-API
    path's, whose unit is the COMPANY (one GET covers every open row it holds). Each row is fed
    by exactly one of the two, so the two blocks partition the class rather than overlapping.

    Every bucket here exists because its absence would let the sweep fail silently:

    - `due` is the URL path's denominator — how many rows the TTL admitted this run. Without it
      `attempted` alone cannot distinguish a healthy sweep from a budget of zero.
    - `budget_refused` is `due - attempted`, less `beside_scan.left_due`. A sweep that refuses
      work must read as refused work, never as a clean corpus.
    - `unprobeable` is due rows with no URL. This mechanism can never reach them by any future
      refinement, so they are reported rather than filtered away. It has no listing-path
      analogue: there the URL is never asked about, so a NULL url costs nothing.
    - `unknown` counts every non-closing outcome, `refetch_gone_after_redirect` included. It is
      the bucket that can disarm the check with no other number moving.
    - `companies_due`/`companies_attempted`/`companies_refused` are the same three facts one
      level up, for the path whose budget counts companies. `companies_refused` also absorbs a
      run given no listing prober at all, which is refused work and must not read as a clean
      corpus.
    - `listing_unknown` is the listing path's disarming bucket, and it is the one to watch: a
      provider that starts answering 200 with an empty `jobs` array, or that moves its list
      endpoint, lands every row here while `listing_absent` goes to 0 for ever.
    - `strikes_cleared` is the drain firing, for BOTH paths. Zero forever alongside a rising
      `gone` or `listing_absent` means the only path out of the strike counter has stopped
      working.
    - `closed_by_url`/`closed_by_listing` say WHICH evidence closed a posting, which is the same
      reason D-325 gave `death_strikes` its own column: one number fed by two signals makes a
      close unattributable. `closed` is derived as their sum — a property, not a field, so the
      identity every existing reader relies on cannot drift from the two halves.
    - `guard_*` are T334's (D-705) second URL population, the open postings of WATCHED boards the
      empty-complete guard has refused for `GUARD_DRAIN_NIGHTS` consecutive pipeline nights, and
      they are an "of which" of the URL fields above, never a third path: `due`, `attempted`
      and `closed_by_url` already include these rows. `guard_boards` is the boards past the
      threshold; `guard_rows` their open rows on providers the URL probe can judge (a row with
      no URL is also in `unprobeable`) and `guard_rows_unjudgeable` the rest (Ashby and
      Greenhouse, whose dead URL answers alive), which stay open and are reported rather than
      asked; `guard_attempted` and `guard_closed`
      are what this run did. `guard_boards > 0` with `guard_attempted` at 0 for many nights is
      the drain not reaching its rows (budget, or no URL); `guard_closed` is the only count that
      says a board's postings left the store.

    Plain ints, never `None`: the whole object is `None` when the sweep did not run, so an
    unmeasured run is stated once at the section rather than fifteen times inside it.
    """

    due: int
    unprobeable: int
    attempted: int
    budget_refused: int
    gone: int
    unknown: int
    alive: int
    closed_by_url: int
    closed_by_listing: int
    strikes_cleared: int
    companies_due: int
    companies_attempted: int
    companies_refused: int
    listing_absent: int
    listing_present: int
    listing_unknown: int
    linkedin_guest: dict[str, int] | None = None
    guard_boards: int = 0
    guard_rows: int = 0
    guard_rows_unjudgeable: int = 0
    guard_attempted: int = 0
    guard_closed: int = 0
    # T344. None when the sweep that built this report did not time its probes.
    cost: tuple[DeathProbeCost, ...] | None = None
    # None when the run gave LinkedIn no head start (no scan, or the LinkedIn lane is off).
    beside_scan: BesideScan | None = None

    @property
    def closed(self) -> int:
        """Every posting this sweep closed, however it was proved. Kept so the readers that
        predate the split — the console line, the markdown, the artifact key — still answer
        "how many did the sweep retire?" with one number."""
        return self.closed_by_url + self.closed_by_listing


def death_probe_to_dict(report: DeathProbeReport | None) -> dict[str, object]:
    """The `death_probe` block. `instrumented: false` and nulls when the sweep did not run —
    never a block of zeros, which would claim a measurement nobody took (D-022/D-023)."""
    if report is None:
        return {
            "instrumented": False,
            "due": None,
            "unprobeable": None,
            "attempted": None,
            "budget_refused": None,
            "gone": None,
            "unknown": None,
            "alive": None,
            "closed": None,
            "closed_by_url": None,
            "closed_by_listing": None,
            "strikes_cleared": None,
            "companies_due": None,
            "companies_attempted": None,
            "companies_refused": None,
            "listing_absent": None,
            "listing_present": None,
            "listing_unknown": None,
            "linkedin_guest": None,
            "guard_boards": None,
            "guard_rows": None,
            "guard_rows_unjudgeable": None,
            "guard_attempted": None,
            "guard_closed": None,
            "cost": None,
            "beside_scan": None,
        }
    return {
        "instrumented": True,
        "due": report.due,
        "unprobeable": report.unprobeable,
        "attempted": report.attempted,
        "budget_refused": report.budget_refused,
        "gone": report.gone,
        "unknown": report.unknown,
        "alive": report.alive,
        # Kept, and kept FIRST of the three, because it is the key every reader that predates
        # T89's split already reads. It is the sum of the two below by construction.
        "closed": report.closed,
        "closed_by_url": report.closed_by_url,
        "closed_by_listing": report.closed_by_listing,
        "strikes_cleared": report.strikes_cleared,
        "companies_due": report.companies_due,
        "companies_attempted": report.companies_attempted,
        "companies_refused": report.companies_refused,
        "listing_absent": report.listing_absent,
        "listing_present": report.listing_present,
        "listing_unknown": report.listing_unknown,
        "linkedin_guest": report.linkedin_guest,
        "guard_boards": report.guard_boards,
        "guard_rows": report.guard_rows,
        "guard_rows_unjudgeable": report.guard_rows_unjudgeable,
        "guard_attempted": report.guard_attempted,
        "guard_closed": report.guard_closed,
        "cost": None if report.cost is None else _death_probe_cost_to_dict(report.cost),
        "beside_scan": None if report.beside_scan is None else {
            "asked": report.beside_scan.asked,
            "taken": report.beside_scan.taken,
            "seconds": round(report.beside_scan.seconds, 3),
            "left_due": report.beside_scan.left_due,
        },
    }


_COST_COUNTS = ("asked", "gone", "alive", "unknown", "closed")


def _cost_sum(rows: Iterable[DeathProbeCost]) -> dict[str, object]:
    listed = list(rows)
    out: dict[str, object] = {k: sum(getattr(r, k) for r in listed) for k in _COST_COUNTS}
    out["seconds"] = round(sum(r.seconds for r in listed), 3)
    return out


def _costliest(rows: tuple[DeathProbeCost, ...]) -> list[DeathProbeCost]:
    return sorted(rows, key=lambda r: (-r.seconds, r.kind, r.host))


def _death_probe_cost_to_dict(rows: tuple[DeathProbeCost, ...]) -> dict[str, object]:
    """T344. Per kind in full; per host, the costliest rows and the rest summed as `other`."""
    ranked = _costliest(rows)
    shown, rest = ranked[:DEATH_PROBE_COST_ROWS], ranked[DEATH_PROBE_COST_ROWS:]
    return {
        **_cost_sum(rows),
        "by_kind": [
            {"kind": kind, **_cost_sum(r for r in rows if r.kind == kind)}
            for kind in sorted({r.kind for r in rows})
        ],
        "hosts": len(rows),
        "rows": [
            {"kind": r.kind, "host": r.host, **_cost_sum([r])} for r in shown
        ],
        "other": _cost_sum(rest) if rest else None,
    }


@dataclass(frozen=True)
class ResumeSweepCounts:
    """What one run did for the Apply and apply-by-hand leads that held only a review-lane stub."""

    due: int = 0
    rendered: int = 0
    failed: int = 0
    #: Of `rendered`, how many shipped the untailored master.
    degraded: int = 0
    #: Due, and left for a later run by the cap.
    over_cap: int = 0
    #: Leads on the same lists with no readable PDF for any other reason. Not swept.
    pdf_missing_other: int = 0


def resume_sweep_to_dict(sweep: ResumeSweepCounts | None) -> dict[str, object]:
    """The `resume_sweep` block. Nulls when the sweep did not run, never zeros (D-022/D-023)."""
    counts = ("due", "rendered", "failed", "degraded", "over_cap", "pdf_missing_other")
    return {
        "instrumented": sweep is not None,
        **{name: None if sweep is None else getattr(sweep, name) for name in counts},
    }


def form_questions_to_dict(sweep: FormQuestionSweep | None) -> dict[str, object]:
    """The `form_questions` block (T96). `instrumented: false` and nulls when the sweep did not
    run — never a block of zeros, the same D-022/D-023 rule `death_probe` above obeys.

    The distinction earns its keep here more than almost anywhere: the sweep is the ONLY reader
    of a requirement that lives on the Greenhouse application form and not in the frozen JD, and
    three measured apply-lane leads carried exactly such a hard stop with zero hits for
    citizen/clearance/ITAR/export in their bodies. `candidates: 0` from a run that never swept
    would read as "no delivered lead had a form to ask about" — which is the same JSON a run with
    no Greenhouse leads at all produces, and the opposite of what happened.

    `unfetched` and `budget_refused` stay apart for the reason `FormQuestionSweep` states: the
    first is a board that would not answer and the second is work this run declined to do. Both
    mean "no questions known" at the lane and they lead to different investigations. The
    reconciliation a consumer can check is `candidates = cached + fetched + unfetched +
    budget_refused`.
    """
    if sweep is None:
        return {
            "instrumented": False,
            "candidates": None,
            "cached": None,
            "fetched": None,
            "unfetched": None,
            "budget_refused": None,
        }
    return {
        "instrumented": True,
        "candidates": sweep.candidates,
        "cached": sweep.cached,
        "fetched": sweep.fetched,
        "unfetched": sweep.unfetched,
        "budget_refused": sweep.budget_refused,
    }


@dataclass(frozen=True)
class GateCounters:
    """T42: the headless final-eligibility-gate judge stage's per-run tally.

    `None` at the `RunFunnel.gate` field means the gate was NOT armed this run
    (`settings.gate.enabled` was False) — never a block of zeros, the same omission
    direction `DeathProbeReport` uses above: a disarmed gate and an armed one that judged
    nothing (every lead already carried a current gate row) are different facts and must
    read differently.

    `judged`/`eligible`/`ineligible`/`uncertain` are PERSISTED counts — what
    `apply_gate_verdicts` actually wrote through the keystone-span gate, never the judge's
    raw `decision` — so `eligible + ineligible + uncertain == judged` always holds.
    `failed_open_batches` counts BATCHES, not leads: a batch of `gate.batch_size` that fails
    open costs at most that many unjudged leads, left unchanged on the slate, never dropped.

    `beyond_slate` (T63) is how many of the judged leads the run did NOT deliver: with
    `gate.depth` above `--top` the judge sees a deeper slate than the tailor does, and the
    surplus is cut before the lane split. It is the ONE place that number is reported — those
    leads are inside the shortlist stage's `capped_by_top_n`, because for delivery that is
    exactly what they were. 0 means the run delivered everything it judged, which is what
    `gate.depth = 0` always produces.

    `candidates`/`cached`/`sent`/`missing_items`/`refused_items` and the three-way
    `seniority_*` split are T107, and they are what make zero judgments legible: an all-cache
    run and a missing prerequisite used to produce identical zeros. Expected fresh-answer
    coverage is measured against `sent`, NEVER against `candidates` — a lead that already
    carried a current verdict was never asked about. `seniority_unclear` is a REAL explicit
    answer from the judge and is never folded into `seniority_unreadable`, which is the absent
    or out-of-catalog case: 215 of the 1,999 stored verdicts are the former.
    """

    judged: int
    eligible: int
    ineligible: int
    uncertain: int
    failed_open_batches: int
    beyond_slate: int = 0
    candidates: int = 0
    cached: int = 0
    sent: int = 0
    missing_items: int = 0
    refused_items: int = 0
    seniority_answered: int = 0
    seniority_unclear: int = 0
    seniority_unreadable: int = 0
    #: T223. Verdicts whose `seniority_fit` was never asked, because the band is `any` (T188);
    #: the fourth part of the split, so the four sum to the answered verdicts again.
    seniority_skipped: int = 0
    readings_absent: int = 0
    #: T113. The standing-queue refresh, apart from the slate counts above because its leads were
    #: never on the slate. `refresh_budget` is the setting itself, so a budget of 0 — not armed —
    #: can be told from an armed refresh that found nothing stale. `refresh_pending_after` is
    #: RE-READ from the store after the refresh committed, never derived from what it sent. The
    #: three counts are `None` when an armed refresh raised — unmeasured, never zero.
    maintenance_skipped: bool = False
    refresh_budget: int = 0
    refresh_candidates: int | None = 0
    refresh_sent: int | None = 0
    refresh_pending_after: int | None = 0
    #: The gate backlog, apart from both for the same reason: its postings ranked below the
    #: slate and none is delivered this run. `backlog_budget` is the setting, the rest are `None`
    #: when an armed backlog raised — the refresh's split exactly.
    backlog_budget: int = 0
    backlog_candidates: int | None = 0
    backlog_unjudgeable: int | None = 0
    backlog_sent: int | None = 0
    backlog_judged: int | None = 0
    backlog_eligible: int | None = 0
    backlog_ineligible: int | None = 0
    backlog_uncertain: int | None = 0
    backlog_failed_open_batches: int | None = 0
    backlog_breaker_skipped: int | None = 0


def gate_to_dict(gate: GateCounters | None) -> dict[str, object]:
    """The `gate` block. `instrumented: false` and nulls when the gate was not armed this
    run — never a block of zeros, which would claim a measurement nobody took."""
    if gate is None:
        return {
            "instrumented": False,
            "judged": None,
            "eligible": None,
            "ineligible": None,
            "uncertain": None,
            "failed_open_batches": None,
            "beyond_slate": None,
            "candidates": None,
            "cached": None,
            "sent": None,
            "missing_items": None,
            "refused_items": None,
            "seniority_answered": None,
            "seniority_unclear": None,
            "seniority_unreadable": None,
            "seniority_skipped": None,
            "readings_absent": None,
            "refresh_budget": None,
            "refresh_candidates": None,
            "refresh_sent": None,
            "refresh_pending_after": None,
            "backlog_budget": None,
            "backlog_candidates": None,
            "backlog_unjudgeable": None,
            "backlog_sent": None,
            "backlog_judged": None,
            "backlog_eligible": None,
            "backlog_ineligible": None,
            "backlog_uncertain": None,
            "backlog_failed_open_batches": None,
            "backlog_breaker_skipped": None,
        }
    armed = gate.refresh_budget > 0
    backlog_armed = gate.backlog_budget > 0
    return {
        "instrumented": True,
        "judged": gate.judged,
        "eligible": gate.eligible,
        "ineligible": gate.ineligible,
        "uncertain": gate.uncertain,
        "failed_open_batches": gate.failed_open_batches,
        "beyond_slate": gate.beyond_slate,
        "candidates": gate.candidates,
        "cached": gate.cached,
        "sent": gate.sent,
        "missing_items": gate.missing_items,
        "refused_items": gate.refused_items,
        "seniority_answered": gate.seniority_answered,
        "seniority_unclear": gate.seniority_unclear,
        "seniority_unreadable": gate.seniority_unreadable,
        "seniority_skipped": gate.seniority_skipped,
        "readings_absent": gate.readings_absent,
        **({"maintenance_skipped": True} if gate.maintenance_skipped else {}),
        "refresh_budget": gate.refresh_budget,
        "refresh_candidates": gate.refresh_candidates if armed else None,
        "refresh_sent": gate.refresh_sent if armed else None,
        "refresh_pending_after": gate.refresh_pending_after if armed else None,
        "backlog_budget": gate.backlog_budget,
        "backlog_candidates": gate.backlog_candidates if backlog_armed else None,
        "backlog_unjudgeable": gate.backlog_unjudgeable if backlog_armed else None,
        "backlog_sent": gate.backlog_sent if backlog_armed else None,
        "backlog_judged": gate.backlog_judged if backlog_armed else None,
        "backlog_eligible": gate.backlog_eligible if backlog_armed else None,
        "backlog_ineligible": gate.backlog_ineligible if backlog_armed else None,
        "backlog_uncertain": gate.backlog_uncertain if backlog_armed else None,
        "backlog_failed_open_batches": gate.backlog_failed_open_batches if backlog_armed else None,
        "backlog_breaker_skipped": gate.backlog_breaker_skipped if backlog_armed else None,
    }


def _gate_lines(gate: GateCounters | None) -> tuple[str, ...]:
    """The `## Gate` paragraph. Three lines rather than one, and a helper rather than three
    conditional expressions on the same `is None`."""
    if gate is None:
        return (
            "not armed — `gate.enabled` was false this run, which is NOT the same as a run "
            "that judged nothing",
        )
    coverage = (
        # The `sent == 0` reading the ticket's fourth point asks for, and it is NOT an alarm:
        # zero coverage of zero items is not a coverage failure. Said in words because the
        # numbers alone read the same as a judge that answered nothing.
        f"nothing was sent to the judge this run: {gate.cached} of {gate.candidates} "
        "candidates already carried a current verdict"
        if gate.sent == 0
        else f"{gate.candidates} candidates · {gate.cached} already current · "
        f"{gate.sent} sent · {gate.missing_items} sent items came back with no verdict · "
        f"{gate.refused_items} answered then refused"
    )
    return (
        f"{gate.judged} judged ({gate.eligible} eligible, {gate.ineligible} ineligible, "
        f"{gate.uncertain} uncertain) · {gate.failed_open_batches} batch(es) failed open · "
        f"{gate.beyond_slate} beyond the delivered slate",
        "",
        coverage,
        "",
        f"`seniority_fit`: {gate.seniority_answered} answered yes/no · "
        f"{gate.seniority_unclear} explicit `unclear` · "
        f"{gate.seniority_unreadable} absent or out-of-catalog · "
        f"{gate.seniority_skipped} not asked (band `any`)",
        "",
        # T151. Stated in words rather than as a bare number, because the number that matters is
        # ZERO and a reader has to be told that a non-zero one means holds were RELEASED, not
        # merely not added.
        f"{gate.readings_absent} delivered lead(s) had NO readable gate reading under the judge's "
        "current inputs — every gate-derived hold on them has silently released"
        if gate.readings_absent
        else "every delivered lead carried a readable gate reading under the judge's current "
        "inputs",
        "",
        # T113. The pending count is the one to watch: staying high run over run means the budget
        # cannot keep up with the re-keys.
        "standing-queue refresh not run (fresh delivery); unmeasured"
        if gate.maintenance_skipped
        else "standing-queue refresh not armed (`gate.refresh_budget = 0`)"
        if not gate.refresh_budget
        else "standing-queue refresh FAILED and measured nothing — see this run's errors"
        if gate.refresh_candidates is None
        else f"standing-queue refresh: {gate.refresh_candidates} lead(s) had a stale gate reading "
        f"· {gate.refresh_sent} sent (budget {gate.refresh_budget}) · "
        f"{gate.refresh_pending_after} still stale after",
        "",
        "backlog not run (fresh delivery); unmeasured"
        if gate.maintenance_skipped
        else "backlog not armed (`gate.backlog_budget = 0`)"
        if not gate.backlog_budget
        else "backlog FAILED and measured nothing — see this run's errors"
        if gate.backlog_candidates is None
        else f"backlog: {gate.backlog_candidates} in-field posting(s) below the slate unjudged, "
        f"{gate.backlog_unjudgeable} of them never sent (a copied page or a stub) · "
        f"{gate.backlog_sent} sent (budget {gate.backlog_budget}) · {gate.backlog_judged} judged "
        f"({gate.backlog_eligible} eligible, {gate.backlog_ineligible} ineligible, "
        f"{gate.backlog_uncertain} uncertain) · {gate.backlog_failed_open_batches} batch(es) "
        f"failed open · {gate.backlog_breaker_skipped} not sent after the breaker tripped",
    )


# The closed catalog of Tier-B rewrite outcomes. `drop_reason` is an untyped string at the
# raise site (`tailor/rewrite/lane.py`), so it is mapped here into named buckets; anything the
# catalog does not name lands in `other`, which is a FAILURE signal (CLAUDE.md: out-of-catalog
# is never a new bucket), not silently discarded.
_FILTER_PREFIX = "filter:"

# `passes_overmatch_filter` (tailor/rewrite/filter.py) emits these three STRUCTURAL rejects
# (empty output, multi-line output, output too long against the source) alongside its
# fabrication catches (invented_entity, invented_skill, added_number). A structural reject is
# not a fabrication and must not inflate B4's `rejected` numerator — see
# `filter_structural_rejected` below.
_STRUCTURAL_FILTER_REASONS = frozenset({"empty", "not_single_line", "too_long"})


@dataclass(frozen=True)
class ApplyLaneCohort:
    """B8's volume cohort: the leads this run delivered that SURVIVED to the apply lane (T110).

    **Named `apply_lane` and not `lanes`, and the two are different populations one word apart.**
    `lanes` above is the JD-ACQUISITION tier (hiringcafe, linkedin) — what a lane fetched INTO the
    corpus. This is the DELIVERY apply lane: which of the leads that came out the far end are
    blindly appliable. The collision is closed in the names rather than in a comment, the same way
    `board_coverage` is kept apart from `coverage`.

    **Why it exists beside the `pdf` stage rather than replacing it.** `pdf.entered` is the leads
    the tailor RENDERED, and it is right about rendering: `pending_tailor` is stamped once, before
    the tailor loop, so the stage's denominator is exactly the population that attempted a render.
    What it is NOT is the population that can be applied to. `runner`'s application-form sweep runs
    AFTER the render and before this artifact is written, so a lead that was rendered into the
    apply lane and then form-hard-stopped in the same run (T91) is counted in `pdf.entered` and is
    held in `_review`, never applyable. `METRICS.md` reads B8's volume half off that stage, so the
    gate was read against a pre-sweep cohort. This is the post-sweep one; the stage keeps its own
    meaning and its own number.

    **Every member is named, not summed.** B8 is a program gate, and a gate read off a bare count
    cannot be audited afterwards: a sample has to be drawn from the population the number came
    from. `placements` carries each lead's `posting_id`, `job_id`, final lane and — for a held one
    — the review reason, so a later audit draws from exactly this cohort.

    `None` on the funnel means the cohort was NOT READ, never that it was empty — the same
    absent-not-zero direction `death_probe`, `form_questions` and `gate` use. An instrumented run
    that delivered no placeable lead carries an empty `placements`, which is a measured zero.
    """

    #: Every PLACEABLE lead this run delivered, in `delivered_unapplied` order. `ineligible` and
    #: `closed` leads are excluded upstream in `store.delivery_queries.apply_lane_cohort`, which
    #: is where the reasoning for each exclusion lives.
    placements: tuple[LanePlacement, ...]

    @property
    def placeable(self) -> int:
        """The denominator: delivered leads that were neither ineligible nor closed."""
        return len(self.placements)

    @property
    def in_apply(self) -> int:
        """**B8's volume reading.** Placeable leads whose final lane is the blind-apply queue."""
        return sum(1 for placement in self.placements if placement.lane == "")


def apply_lane_to_dict(cohort: ApplyLaneCohort | None) -> dict[str, object]:
    """The apply-lane section. `instrumented: false` and nulls when the cohort was not read —
    never a block of zeros, which would claim a measurement nobody took."""
    if cohort is None:
        return {"instrumented": False, "placeable": None, "in_apply": None, "leads": []}
    return {
        "instrumented": True,
        "placeable": cohort.placeable,
        # B8's volume half. Read THIS, not `stages[].pdf.entered`, which is the render
        # denominator and still counts a lead the form sweep hard-stopped after it rendered.
        "in_apply": cohort.in_apply,
        "leads": [
            {
                "posting_id": placement.posting_id,
                "job_id": placement.job_id,
                # `""` is the blind-apply queue, `_review` a held lead. Named rather than
                # reduced to a boolean so the value is the same string the folder tree uses.
                "lane": placement.lane,
                # null exactly when `lane` is the apply queue. From the SAME lane decision as
                # `lane` beside it, so the two can never name different branches.
                "review_reason": placement.review_reason,
            }
            for placement in cohort.placements
        ],
    }


def _apply_lane_lines(cohort: ApplyLaneCohort | None) -> list[str]:
    """The human half of the apply-lane section."""
    lines = ["", "## Apply lane", ""]
    if cohort is None:
        return lines + [
            "*NOT READ. The final-lane cohort was not collected for this run, so how many of "
            "its leads are blindly appliable is unknown and is reported as unmeasured rather "
            "than as zero.*",
        ]
    held: Counter[str] = Counter(
        placement.review_reason or "unnamed"
        for placement in cohort.placements
        if placement.lane != ""
    )
    lines += [
        f"**{cohort.in_apply} of {cohort.placeable} placeable lead(s) reached the blind-apply "
        "queue.**",
        "",
        # The count is B8's volume reading.
        "*This is the apply lane's volume, and it is NOT the `pdf` stage's `entered` above. That "
        "stage counts leads that attempted a RENDER, which is decided before the tailor loop; "
        "this counts leads that survive every gate that runs after it — including the "
        "application-form sweep, which routes a rendered lead to review in the same run. The two "
        "agree exactly when nothing downstream of the render moved a lead.*",
    ]
    if held:
        lines += [
            "",
            "| held for | leads |",
            "|---|---:|",
            *(f"| {reason} | {count} |" for reason, count in held.most_common()),
        ]
    return lines


@dataclass(frozen=True)
class StoreSize:
    """The store file's size on disk when the funnel was assembled (T317).

    `None` in a field means that `os.stat` failed, not that the file is empty. The WAL is `0`
    when no `-wal` file exists: SQLite removes it at the last checkpoint, which is a real size.
    """

    db_bytes: int | None
    wal_bytes: int | None


def store_size_to_dict(size: StoreSize | None) -> dict[str, object] | None:
    """The `store_size` section. `None` (JSON `null`) when it was not recorded for this run."""
    if size is None:
        return None
    return {"db_bytes": size.db_bytes, "wal_bytes": size.wal_bytes}


def _store_size_lines(size: StoreSize | None) -> list[str]:
    lines = ["", "## Store size", ""]
    if size is None:
        return lines + ["*NOT RECORDED for this run — unmeasured, not zero.*"]

    def show(value: int | None) -> str:
        return "unreadable" if value is None else f"{value:,} bytes"

    return lines + [f"db {show(size.db_bytes)} · wal {show(size.wal_bytes)}"]


def buried_to_dict(buried: BuriedLeads | None) -> dict[str, object]:
    """The buried section (`store.buried_queries.buried_good_leads`), as counts. `instrumented:
    false` and nulls when it was not read.

    A REPORTED standing population, not a stage and not a drop: no posting here left the funnel
    this run, so it is added to nothing and subtracted from nothing. The `stale_*` pair — cleared
    only under an OLDER judge key, never re-judged — is a separate population, never summed with
    the current-key pair.
    """
    if buried is None:
        return {
            "instrumented": False, "open": None, "closed": None,
            "stale_open": None, "stale_closed": None,
        }
    return {
        "instrumented": True, "open": len(buried.open), "closed": len(buried.closed),
        "stale_open": len(buried.stale_open), "stale_closed": len(buried.stale_closed),
    }


def _buried_lines(buried: BuriedLeads | None) -> list[str]:
    """The human half of the buried section."""
    lines = ["", "## Judge-cleared, never delivered", ""]
    if buried is None:
        return lines + ["*NOT READ for this run — unmeasured, not zero.*"]
    return lines + [
        f"**{len(buried.open)} open, {len(buried.closed)} closed.**",
        "",
        "*Postings whose current final-gate verdict is `eligible` with seniority fit `yes` and "
        "whose job was never built. A reported number, not a drop: it reconciles against "
        "nothing above. A closed one is a good job that ranked below `--top` until it came "
        "down.*",
        "",
        "**Cleared under an older judge key, never re-judged: "
        f"{len(buried.stale_open)} open, {len(buried.stale_closed)} closed.**",
        "",
        "*Postings with no verdict under the current key whose newest final-gate row is "
        "`eligible` with seniority fit `yes`. The refresh re-judges delivered rows only, so these "
        "are never asked again. Disjoint from the line above and never added to it.*",
    ]


@dataclass(frozen=True)
class FabricationCounters:
    """P0 item 8 / bar metric B4: the fabrication gate's per-lane tally.

    Tier B is the LLM-assisted lane, the only one that can fabricate — Tier A is structural and
    cannot. `judge_rejected` and `overmatch_filtered` are the two truth gates: the fail-closed
    entailment judge and the deterministic overmatch filter. `budget`/`error`/`no_candidate`/
    `lane_dead` are non-fabrication fallbacks. `other` counts any `drop_reason` the closed
    catalog does not name and is a defect if non-zero.

    `lane_dead` (P3 slice 5, D-146) counts bullets dropped because the LLM credential was
    already dead for the rest of the invocation — no call was made for most of them, so it is
    the one fallback that is not evidence about the bullet at all. Counted apart from `error`
    for exactly that reason: `error` means the provider failed on THIS bullet and the next may
    succeed, `lane_dead` means nothing further was attempted.

    Not instrumented for Tier A: its own fail-safe (`TierASafetyError`) has no counter yet, and
    `bullets_seen` counts only bullets that reached the Tier-B lane. Zero here means Tier B did
    not run (LLM tailoring off), which is an honest zero, not a hidden one.

    `provenance_rejected` (P1b) counts rewords vetoed by the token-provenance check — deliberately
    over-broad, so it is reported distinctly and deliberately excluded from `rejected` below: a
    conservative veto is not a caught fabrication.

    `lift_rejected` (P4 item 1, D-048) counts rewords vetoed by the deterministic overmatch
    guard (`drop_reason="overmatch"`) — a verbatim JD-span lift or a copy of the JD's own
    unusual capitalization of a non-canonical term. Same treatment as `provenance_rejected`
    and reported distinctly from `overmatch_filtered` above (an unrelated, older, pre-judge
    invented-entity/skill filter that shares the "overmatch" name by coincidence): a
    style/lift veto is conservative, not a caught fabrication, so it too is excluded from
    `rejected` below.

    `banned_register_rejected` / `buzzword_rejected` / `verb_diversity_rejected` (P4 item
    3a) count the three new craft-register guards — a closed-catalog AI-résumé cliché
    (`drop_reason="banned_register"`), a per-bullet buzzword-density ceiling
    (`"buzzword_density"`), and the résumé-wide verb-opening-diversity post-pass demoting
    an excess-repeat rewrite (`"verb_repeat"`). Same treatment as `provenance_rejected` and
    `lift_rejected`: these are craft/register vetoes, not caught fabrications, so all three
    are excluded from `rejected` below.

    `requirement_echo_rejected` (P4 item 3b) counts rewords vetoed for RESTATING a JD
    qualification instead of describing real work (`drop_reason="requirement_echo"`) — the
    paraphrase case `lift_rejected`'s verbatim-lift check is silent on. Same treatment as
    the other craft/register vetoes: excluded from `rejected` below.

    `filter_structural_rejected` (P4 checkpoint fix) counts the three STRUCTURAL rejects the
    pre-judge overmatch filter also emits (`filter:empty`, `filter:not_single_line`,
    `filter:too_long`) — an empty/multi-line/too-long candidate is a structural malformation,
    not a fabrication, so unlike its sibling reasons under `_FILTER_PREFIX` it is EXCLUDED
    from `overmatch_filtered` and therefore from `rejected` below.
    """

    lane: str
    bullets_seen: int
    kept: int
    unchanged: int
    judge_rejected: int
    overmatch_filtered: int
    budget: int
    error: int
    no_candidate: int
    lane_dead: int
    provenance_rejected: int
    lift_rejected: int
    banned_register_rejected: int
    buzzword_rejected: int
    verb_diversity_rejected: int
    requirement_echo_rejected: int
    filter_structural_rejected: int
    other: int

    @property
    def rejected(self) -> int:
        """The two truth-gate rejections — what bar metric B4 is 0-or-not against."""
        return self.judge_rejected + self.overmatch_filtered


def build_fabrication_counters(
    rewrite_rows: Sequence[dict[str, object]], *, lane: str = "tier_b"
) -> FabricationCounters:
    """Fold per-bullet Tier-B rewrite rows into the closed outcome catalog. Pure."""
    kept = unchanged = judge = overmatch = budget = error = no_candidate = provenance = 0
    lift = banned_register = buzzword = verb_diversity = requirement_echo = other = 0
    filter_structural = lane_dead = 0
    for row in rewrite_rows:
        if row.get("kept"):
            kept += 1
            continue
        reason = row.get("drop_reason")
        if reason == "unchanged":
            unchanged += 1
        elif reason == "judge":
            judge += 1
        elif isinstance(reason, str) and reason.startswith(_FILTER_PREFIX):
            if reason[len(_FILTER_PREFIX) :] in _STRUCTURAL_FILTER_REASONS:
                filter_structural += 1
            else:
                overmatch += 1
        elif reason == "budget":
            budget += 1
        elif reason == "error":
            error += 1
        elif reason == "no_candidate":
            no_candidate += 1
        elif reason == "lane_dead":
            lane_dead += 1
        elif reason == "provenance":
            provenance += 1
        elif reason == "overmatch":
            lift += 1
        elif reason == "banned_register":
            banned_register += 1
        elif reason == "buzzword_density":
            buzzword += 1
        elif reason == "verb_repeat":
            verb_diversity += 1
        elif reason == "requirement_echo":
            requirement_echo += 1
        else:
            other += 1
    return FabricationCounters(
        lane=lane,
        bullets_seen=len(rewrite_rows),
        kept=kept,
        unchanged=unchanged,
        judge_rejected=judge,
        overmatch_filtered=overmatch,
        budget=budget,
        error=error,
        no_candidate=no_candidate,
        lane_dead=lane_dead,
        provenance_rejected=provenance,
        lift_rejected=lift,
        banned_register_rejected=banned_register,
        buzzword_rejected=buzzword,
        verb_diversity_rejected=verb_diversity,
        requirement_echo_rejected=requirement_echo,
        filter_structural_rejected=filter_structural,
        other=other,
    )


@dataclass(frozen=True)
class ProjectionCounters:
    """P5a: the per-lead projection tally, in the shape the `projection` stage needs.

    `drops` names ONLY the outcomes that actually occurred — one `Drop` per non-`PROJECTED`
    member the pipeline counted, and nothing at all for a member nothing reached. That is the
    same absent-versus-zero rule the rest of this module applies (D-023), and it is the reason
    this fold exists instead of the stage reading the counter directly.
    """

    projected: int
    drops: tuple[Drop, ...]


def build_projection_counters(
    outcomes: Mapping[ProjectionLeadOutcome, int],
) -> ProjectionCounters:
    """Fold the per-lead outcome counter into (advanced, drops). Pure.

    **ITERATES the counter; never indexes it.** `summary.projection_outcomes` is a `Counter`, so
    `outcomes[SOME_OUTCOME]` returns 0 for a member nothing reached — walking
    `ProjectionLeadOutcome` and indexing would therefore emit a drop of 0 for every outcome that
    never occurred, and the distinction between "no lead hit this" and "this bucket is empty"
    would be gone with no test failing. `in` and `.items()` only.

    The catalog is closed by the key TYPE, not by an enumeration here, so there is no `other`
    bucket to fall into: `pipeline/runner._projection_scope` routes every projection failure
    through the two classifiers, both of which raise on a cause their catalog does not name, so an
    out-of-catalog outcome cannot reach this fold at all. Contrast `build_fabrication_counters`,
    whose input is an untyped `drop_reason` string and which therefore needs one.

    Drops are sorted by reason so two runs with the same outcomes render the same artifact — a
    `Counter` iterates in first-increment order, which is whichever lead happened to fail first.
    """
    projected = 0
    drops: list[Drop] = []
    for outcome, count in outcomes.items():
        if outcome is ProjectionLeadOutcome.PROJECTED:
            projected = count
        else:
            drops.append(Drop(reason=outcome.value, count=count))
    return ProjectionCounters(
        projected=projected, drops=tuple(sorted(drops, key=lambda drop: drop.reason))
    )


@dataclass(frozen=True)
class CoverageSummary:
    """P4 item 6: this run's keyword-coverage roll-up across leads. A REPORT, never a gate.

    `leads_measured` is how many leads produced a coverage report at all; `leads_with_fraction`
    is the subset whose JD named at least one recognized requirement term (a JD with none has
    `fraction is None`, and averaging that in would be dividing by an undefined denominator).
    `mean`/`median` are `None` — never 0.0 — when no lead has a fraction, for the same reason a
    single lead's fraction is: 0.0 asserts "covers none of many requirements", not "nothing to
    measure". `top_missing` names the requirement terms most leads lacked, most-frequent first.
    """

    leads_measured: int
    leads_with_fraction: int
    mean_fraction: float | None
    median_fraction: float | None
    top_missing: tuple[tuple[str, int], ...]


def build_coverage_summary(
    coverages: Sequence[CoverageReport | None],
) -> CoverageSummary:
    """Fold per-lead coverage reports into a run-level summary. Pure; mirrors
    `build_fabrication_counters`. A 0-lead run (or one where every measurement was unavailable)
    fabricates nothing: zero leads measured, `None` averages, no missing terms."""
    measured = [c for c in coverages if c is not None]
    fractions = [c.fraction for c in measured if c.fraction is not None]
    missing: Counter[str] = Counter()
    for report in measured:
        missing.update(report.missing)
    top_missing = tuple(
        sorted(missing.items(), key=lambda kv: (-kv[1], kv[0]))[:_TOP_MISSING]
    )
    return CoverageSummary(
        leads_measured=len(measured),
        leads_with_fraction=len(fractions),
        mean_fraction=sum(fractions) / len(fractions) if fractions else None,
        median_fraction=statistics.median(fractions) if fractions else None,
        top_missing=top_missing,
    )


@dataclass(frozen=True)
class LaneReport:
    """What one JD-acquisition lane did this run (spec §4.4, §4.6).

    Deliberately NOT a funnel stage, for the same reason `ScanContext` is not: a lane ADDS to the
    corpus, so its attempts do not enter at any stage's `entered` and cannot be reconciled
    against one. Chaining it into the funnel would be arithmetic that is wrong on every run.

    `counts` carries all twelve `AcquisitionOutcome` keys, always, because `AcquisitionTally`
    instruments all twelve: a 0 here is a MEASURED zero. Dropping the empty ones would turn it back
    into an absence, which is the confusion that hid the prior art's browser tier for 11 runs.

    `is_silent_outage` is carried rather than left to the reader to derive. It is deliberately
    not `resolved == 0`: a lane with nothing to do is not an outage, and reporting one would
    train the reader to ignore the signal on the day it means something.

    `admitted` and `refused` are the two sides of the per-run company cap, as the
    `(provider, slug)` pairs the store keys a company on. Refusals are IDENTIFIED and not merely
    counted — a company dropped silently is indistinguishable from one the lane never saw, and
    that difference is the whole diagnostic value. `admitted` holds the companies the cap
    APPROVED — those the store did not already hold **at approval time** — so its length says
    whether the cap bound the run, and a lane that spent its whole cap on companies already
    stored would otherwise report a full admission list and no new reach at all.

    `persisted_new` IS THE REACH THIS RUN ADDED, and it is a third quantity because `admitted`
    is not that number. Admission is decided BEFORE a company's bodies are fetched — that
    ordering is what makes the cap save requests instead of discarding paid-for ones — so an
    approved company whose every body request failed, or whose bodies fell outside the remaining
    body budget, emits no `LaneCompanySnapshot`, is never handed to `upsert_lane_company`, and
    gets NO company row. It is approved and never stored. Measured over the store's whole funnel
    history, 214 of 1,342 admissions (15.9%) across 27 of 27 runs were never persisted, never
    once in the other direction; the headline expansion run reported 19 admitted against 7 rows.
    It is the subset of `admitted` whose snapshots landed, so it is never the applied-snapshot
    count: a company the store ALREADY held also lands a snapshot and belongs in neither list,
    having added no reach.

    `search_pages` is `(search url, pages fetched)` per search the lane made, and it is here for
    the one thing a posting count cannot say: whether a facet stopped because it RAN OUT of
    results or because it hit the configured page ceiling. The second is reach the run left on
    the table, and inferring it from a total would need the ceiling, the page size and the facet
    count that produced it. Empty for a lane whose search does not paginate.

    `search_outcomes` is how each of those searches ENDED, index for index (T144): a facet the
    host cut short on page 2 reports the same depth as one that ran out there, and only this
    separates them. Empty for a lane that makes no search or does not report it.

    `second_try` is what asking a refused request once more brought (T552). `counts` holds each ad
    once, by how it ended, so nothing else in the report can say it. `None` for a lane that never
    asks twice.

    `fetch_seconds` and `apply_seconds` split the lane's cost at the one boundary that matters
    for what to do about it, and they are two numbers rather than one for that reason. D-343 timed
    the `lanes` STAGE and found it costs 6.5 min while swinging 4x run to run for MORE work
    (run 129: ~276 lane requests in 6.5 min against run 128's ~223 in ~26.8), with the cause
    unestablished. A stage total cannot separate the two candidate causes: upstream throttling —
    LinkedIn is one host behind a 1.0 s pace with 429-retry backoff — lands in `fetch_seconds`,
    whereas contention on `apply_board`, the pipeline's single writer, lands in `apply_seconds`.
    Per LANE as well as per half, because the stage runs hiringcafe and linkedin sequentially and
    a stage total attributes nothing to either.

    `None` means NOT MEASURED, never zero — the same convention `stage_durations` uses, and it is
    load-bearing here: a lane that raised before it was timed must not report 0.0 s of work.

    `stage_elapsed_seconds` is a THIRD, later number (SP2), and answers a different question
    than the two above: not what THIS lane cost, but how long the whole lane STAGE's background
    thread ran, wall clock. Before SP2 that number was exactly `stage_durations["lanes"]`; once
    the stage's thread starts as soon as the run row exists and overlaps the board scan, that
    stage duration collapses to the residual join wait, and this is what still answers "how
    long did the lanes actually take" -- the same value on every `LaneReport` the stage
    produced that run, because it is a property of the STAGE, not of any one lane. `None` when
    the stage ran inline rather than on the background thread (`skip_scan=True`, where there is
    no scan to overlap and the run's own `stage_durations["lanes"]` already answers this).
    """

    name: str
    counts: Mapping[str, int]
    attempted: int
    resolved: int
    is_silent_outage: bool
    admitted: tuple[tuple[str, str], ...]
    refused: tuple[tuple[str, str], ...]
    persisted_new: tuple[tuple[str, str], ...]
    search_pages: tuple[tuple[str, int], ...] = ()
    search_outcomes: tuple[SearchOutcome, ...] = ()
    second_try: SecondTry | None = None
    # `LaneResult.not_attemptable`: tenant data the lane searches with is undeclared, so nothing
    # was requested for it (T188). `None` when the lane had everything it searches with.
    not_attemptable: str | None = None
    # `LaneResult.not_attempted`, rendered (`unsupported_country:ATA`): parts of the search nothing
    # was requested for, whether or not the lane requested anything else (T188b).
    not_attempted: tuple[str, ...] = ()
    fetch_seconds: float | None = None
    apply_seconds: float | None = None
    stage_elapsed_seconds: float | None = None
    # T191. How many company snapshots the apply landed — each writes one `scan_kind='lane'`
    # `board_scans` row, which is what the funnel recounts it against. `None` means NOT
    # MEASURED, and the cross-check is then omitted rather than compared with a zero.
    snapshots: int | None = None
    # `AcquisitionTally.skipped`: `counts["not_attemptable"]` by cause (T492). Empty when the lane
    # skipped nothing or does not tell its causes apart.
    skipped: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class StageDuration:
    """Wall clock between two pipeline stage boundaries.

    The run's OWN cost breakdown, and it is not derivable from anything else the artifact
    carries. `scan.fetch_cost` answers "what did this provider cost the scan", but every stage
    after the scan — the projection preflight, the lanes, the death probe, eligibility,
    liveness, the tailor loop — is timed nowhere: run 128 spent 26.8 minutes between its last
    board apply and its first lane apply and no artifact could say on which. Reconstructing it
    afterwards meant joining four tables on their side-effect timestamps and guessing at the
    stages that write no rows at all.

    Measured with `perf_counter`, not `utcnow`: these are durations and a wall-clock
    subtraction is wrong across an NTP step. Recorded at BOUNDARIES rather than by wrapping
    each stage, so a stage that returned early or raised still contributes its cost to the
    next mark instead of vanishing — the durations therefore sum to the run's wall clock by
    construction, which is what makes an unaccounted block impossible to hide.
    """

    name: str
    seconds: float


@dataclass(frozen=True)
class SectionTiming:
    """What collecting one funnel section cost, in seconds (T361).

    The store reads that build each section, timed with `perf_counter` by the collector. It is
    NOT `StageDuration`: that is the pipeline's stage clock, closed before the funnel is built,
    and a tail cost must not leak into it (D-343, D-656).
    """

    name: str
    seconds: float


@dataclass(frozen=True)
class ProviderFetchCost:
    """One provider's FETCH wall clock this run — the run-cost unit that was missing.

    Why the artifact needed this at all: `board_scans.started_at -> finished_at` times the
    APPLY, because `apply_board` is handed an already-fetched snapshot, so those timestamps
    summed to ~26 s of a ~3,300 s run and any attribution built on them is wrong. The only
    other available signal was the gap between consecutive scan completions, and the scan
    fetches through a `scan_workers`-wide pool, so those gaps sum to wall clock by
    construction and cannot be read as one board's cost.

    `seconds` is therefore the sum of measured FETCH durations, which is concurrency-free and
    additive: it answers "what did this provider cost" without assuming how many workers ran.
    Divide by `boards` for a per-board LATENCY. To predict added WALL CLOCK for new boards,
    divide that latency by `scan_workers` — the two are different questions and conflating
    them is what made a 14 s/board average mispredict a 346-board run by 24 minutes.

    `untimed` is never folded into `boards` or `seconds`: it counts boards that reached the
    coordinator with no measurement, so a partial number reads as partial.
    """

    provider: str
    boards: int
    seconds: float
    untimed: int = 0

    @property
    def mean_latency_seconds(self) -> float | None:
        """None when nothing was timed — an uncomputable mean is not zero."""
        timed = self.boards - self.untimed
        return self.seconds / timed if timed > 0 else None


@dataclass(frozen=True)
class PendingDetailReport:
    """The pending-detail retry's account for one run (T354e).

    Deliberately NOT a funnel edge: a pending record is not a posting, so
    nothing here enters, leaves or drops from the corpus counts above. Every
    figure is a measured event of THIS run — the dispositions the scan actually
    reconciled (`scan.apply` wrote them in each board's transaction), tallied
    by the scan coordinator from `pending_outcomes` before the apply, beside
    the throttle accounting and for the same reason; the retry GETs issued,
    counted by the provider where the retry request is decided; and the open
    records left in the table after the scan, read from the store itself.

    The six dispositions are a closed partition of the outcomes reconciled, kept
    unfolded: `failed`/`deferred` keep or open a record, `healed` drops it because
    the posting exists, `gone`/`expired`/`dropped` drop it with no live posting.
    A heal a cap-failed board stripped is a `deferred` on that verdict, never a
    heal — the posting was never stored, so counting it one would overstate
    recovery. `requests_per_recovered` is `retry_gets / healed`, and `None`
    when nothing healed — an undefined ratio is not 0, and a 0 would read as
    "recovered for free" on a night that recovered nothing.

    A run with no pending work still carries this report — all zeros, plus the
    open count — on the `scan.ran` rule: the retry ran and found nothing,
    which is a measured statement, not an absent one. There is no such block
    on a `--no-scan` run: `ScanContext.pending_details` is `None` there.
    """

    healed: int = 0
    failed: int = 0
    deferred: int = 0
    gone: int = 0
    expired: int = 0
    dropped: int = 0
    retry_gets: int = 0
    open: int = 0

    @property
    def requests_per_recovered(self) -> float | None:
        """Retry GETs per healed detail. `None` when nothing healed."""
        return self.retry_gets / self.healed if self.healed > 0 else None


@dataclass(frozen=True)
class HostFetchCost:
    """One host's chain through the scan's `Fetcher` (T343; `core/politeness.HostCost`).

    Requests to one host are serial, so the scan cannot end before its longest host chain does
    (T349). `span_seconds` is that chain, from its first request asking for the host's lock to its
    last releasing it; `service_seconds` and `pace_seconds` are the time the lock was held, sending
    (retries and backoff included) and pacing; the rest of the span is the host idle.
    `lock_wait_seconds` is summed over threads, so it can exceed the span. `attempts` counts
    physical sends (retries and redirect hops included). `in_flight` is requests not yet ended
    when the scan finished (a board abandoned at its deadline): their time is in no sum here.
    `first_request_seconds` is when the first request asked for the host's lock, in seconds from
    the start of dispatch (T360): a host ordered by its busy time starts early, and this is where
    that shows. None when not measured.
    """

    host: str
    requests: int
    attempts: int
    span_seconds: float
    service_seconds: float
    pace_seconds: float
    lock_wait_seconds: float
    in_flight: int = 0
    first_request_seconds: float | None = None


#: The artifact keeps the longest chains only: a nightly reaches ~1,500 hosts, nearly all of them
#: one Workday tenant each, and the question is which chain ends the scan.
HOST_COST_ROWS = 20


@dataclass(frozen=True)
class ScanContext:
    """Scan throughput. Deliberately NOT a funnel edge.

    `postings_seen` counts postings a board LISTED this run — an unchanged board returns 304
    and lists none — while the funnel's head is every open posting in the store. Chaining one
    into the other would be arithmetic that is wrong on every run with an unchanged board,
    and on every `--no-scan` run it would be wrong by the entire corpus.
    """

    ran: bool
    boards_attempted: int = 0
    # `ScanSummary` sorts every attempted board into exactly one of these five, so together
    # they PARTITION `boards_attempted`. Publishing only `complete` and `failed` left the other
    # two invisible and the reader subtracting: run 126 read "346 attempted · 166 complete ·
    # 1 failed", which invites the conclusion that 179 boards silently did nothing when in
    # truth 39 were `partial` (a detail budget truncated them) and 140 `unchanged` (HTTP 304).
    # Two dropped buckets, and the reconciliation was not merely unstated but uncheckable.
    boards_complete: int = 0
    boards_partial: int = 0
    boards_unchanged: int = 0
    boards_failed: int = 0
    # T340: the fifth member. A newest-first board read only to its head; it lists postings and
    # closes nothing. 0 until a head scan is armed, which is measured, not absent.
    boards_head: int = 0
    dead_boards: tuple[str, ...] = ()
    #: T502: each board that failed every scan for days, when it last worked, and its error.
    silent_boards: tuple[tuple[str, str], ...] = ()
    postings_seen: int = 0
    # T39. A SUBSET of `boards_complete`, not a partition member: `apply_board`'s guard
    # (`_empty_complete_is_evidence_of_nothing`) still counts the board `complete`, it only
    # refuses to treat the empty answer as closure. Slugs, not a count, mirroring
    # `ScanSummary.empty_complete_guarded` one layer down — "which board" is the operator's
    # first question. `()` on a `--no-scan` run, the same as every other scan-only field here.
    empty_complete_guarded: tuple[str, ...] = ()
    # T74. What a provider's measured-transient throttle cost this run: extra requests
    # (`throttle_retries`) and boards that still lost rows to it (`throttle_exhausted`). The
    # named boards are a SUBSET of `boards_partial`, never a partition member — the
    # provider forces `partial` on any abandonment precisely so `apply_board` cannot close what
    # the throttle stopped it listing. `0` / `()` on a run no throttle touched, which is every
    # healthy run and is a different statement from the key being absent.
    throttle_retries: int = 0
    throttle_exhausted: tuple[str, ...] = ()
    # T560. Boards asked a second time after a refused request, those that came back better,
    # and those the retry tail left unasked. All `0` on a run nothing refused.
    boards_retried: int = 0
    boards_retried_better: int = 0
    boards_retry_not_asked: int = 0
    # None means NOT MEASURED (a `--no-scan` run, or a stored funnel written before D-330),
    # which is a different statement from an empty tuple ("scanned, and nothing was timed").
    fetch_cost: tuple[ProviderFetchCost, ...] | None = None
    # T343. Every host the scan's `Fetcher` reached, None when not measured (on the `fetch_cost`
    # rule). The lanes use their own `Fetcher`, so their requests are absent here, but their
    # hold on a shared host's lock shows as this scan's `lock_wait_seconds`.
    host_cost: tuple[HostFetchCost, ...] | None = None
    # T117. The STANDING population no liveness owner can retire: watched boards with no
    # `complete` scan EVER recorded, and the open postings under them. Absence closure needs a
    # `complete` snapshot (`scan/apply.py`) and the death sweep excludes a watched company by
    # construction (`pipeline/death_probe.py::unreachable_by_the_scanner`), so a board here has
    # neither owner. NOT a partition member and NOT a subset of any board bucket above: those
    # four count THIS RUN's attempts, and a board listed here may not have been attempted at
    # all. `boards_partial` is the per-run EVENT and was always published; this is the standing
    # cohort behind it, which nothing counted — 8 boards and 16,510 open postings on the live
    # store when it was first measured. Named AND counted, because "which board" is the
    # operator's first question and "how many postings" is the size of the hole.
    # `None` means NOT MEASURED, exactly as `fetch_cost` above: a `--no-scan` run leaves the
    # scan history a run older than the artifact, and `()` would be a false all-clear.
    watched_never_complete: tuple[NeverCompleteBoard, ...] | None = None
    # T126. The SECOND liveness cohort, beside the one above and DISJOINT from it: a board that
    # HAS completed a scan, but not within a day. `watched_never_complete` cannot see it — the
    # board has a `complete` on record — so a board that completed once and stopped was in
    # neither cohort and nothing reported it. Carried as an age per board rather than as one
    # number: "which board, and how far behind" is the actionable part, and the run log renders
    # it as banded counts so a fleet-sized cohort stays readable.
    #
    # REPORTING ONLY. Nothing consumes it: no posting is retired, probed or suppressed by age,
    # and a stale board may simply be answering `304 Not Modified` every run.
    #
    # `None` means NOT MEASURED, on the `watched_never_complete` / `fetch_cost` rule: `()` here
    # is the measured all-clear (every watched board completed on its last opportunity).
    watched_stale_complete: tuple[StaleCompleteBoard, ...] | None = None
    # T354e. This run's pending-detail dispositions, retry GETs and open records
    # (`PendingDetailReport`). `None` means NOT MEASURED — a `--no-scan` run,
    # or a funnel built outside the pipeline — on the `fetch_cost` rule:
    # a scan that ran and found no pending work reports all zeros, which is a
    # different statement from a scan that never ran. Not a partition member
    # of `boards_attempted` and not a funnel edge: a pending record is not a
    # posting, so nothing in here enters the identity above.
    pending_details: PendingDetailReport | None = None

    @property
    def boards_reconciled(self) -> bool | None:
        """None when no scan ran — an uncomputable identity is not a pass (see `Stage`)."""
        if not self.ran:
            return None
        return (
            self.boards_complete
            + self.boards_partial
            + self.boards_unchanged
            + self.boards_failed
            + self.boards_head
        ) == self.boards_attempted


@dataclass(frozen=True)
class RunFunnel:
    run_id: int
    started_at: datetime | None
    finished_at: datetime | None
    manifest: RunManifest
    scan: ScanContext
    stages: tuple[Stage, ...]
    leads: tuple[Lead, ...]
    cross_checks: tuple[CrossCheck, ...]
    sources: tuple[SourceOutcome, ...]
    source_totals: tuple[SourceTotal, ...]
    stub_rate: StubRate
    liveness: LivenessCheck
    fabrication: FabricationCounters
    coverage: CoverageSummary
    abstain: AbstainReport
    unattributed_evaluations: int
    errors: tuple[str, ...] = ()
    board_moves: tuple[str, ...] = ()
    fatal: str | None = None
    # D-274. `None` means the coverage load FAILED, not that coverage is zero — a run whose
    # boards were all unreadable still produces a real report (every board `unscanned`,
    # `global_ratio` None), so the two cases stay distinguishable.
    board_coverage: BoardCoverageReport | None = None
    # One entry per lane that RETURNED a result this run. Empty means no lane ran — the default,
    # since `settings.lanes_enabled` ships `()`. A lane that raised is absent from here and
    # present in `errors`, which is the honest pair: it produced no counts to report.
    lanes: tuple[LaneReport, ...] = ()
    # D-325. `None` means the measured-death sweep did NOT run this run — no prober was
    # supplied — which is not the same as a sweep that found nothing. A block of zeros would
    # claim a measurement nobody took, the same rule `LivenessCheck` applies above.
    death_probe: DeathProbeReport | None = None
    # T96. `None` means the Greenhouse application-form sweep did NOT run this run — no fetcher
    # was supplied, the budget is 0 (disarmed), or the sweep raised — which is not the same as a
    # sweep that found no Greenhouse leads to ask about. Same omission direction as
    # `death_probe` above, and it matters more here: the form is the only place a citizenship or
    # export-control hard stop appears for some requisitions, so a zeroed section would say the
    # delivered slate had been checked.
    form_questions: FormQuestionSweep | None = None
    resume_sweep: ResumeSweepCounts | None = None
    fresh_hours: int | None = None
    # T42. `None` means the gate was NOT armed this run (`settings.gate.enabled` False) —
    # not the same as an armed run that judged nothing, the same omission direction
    # `death_probe` above uses.
    gate: GateCounters | None = None
    # T110. `None` means the final-lane cohort was NOT read — a funnel built without a store
    # behind it, or one written before this existed — never that no lead reached the apply lane.
    # Same omission direction as `gate` above, and it matters here for the same reason it does
    # there: B8's volume half is read off this, and a zeroed block would read as a failed gate.
    apply_lane: ApplyLaneCohort | None = None
    # `None` means the buried population was NOT read, never that nothing is buried.
    buried: BuriedLeads | None = None
    # Wall clock per pipeline stage, in the order the stages ran. `None` means NOT MEASURED —
    # a stored funnel written before this shipped, or a caller that did not time the run —
    # which is a different statement from `()`, "timed, and no stage boundary was reached".
    # `run_pipeline` never emits `()`: its last mark is in a `finally`, so any run that reaches
    # the funnel has at least two rows. The empty tuple exists for a direct `build_run_funnel`
    # caller, and the two states are kept apart so neither has to be inferred from the other.
    stage_durations: tuple[StageDuration, ...] | None = None
    # T137. The `manifest` fields whose value moved between the identity read before ranking and
    # the END reading the manifest publishes. `()` is a run whose identity held throughout; `None`
    # means NOT MEASURED — a funnel built outside `run_pipeline`, or a start reading that failed.
    identity_drift: tuple[str, ...] | None = None
    # T137. `None` means not recorded, never "no code" or "no flags".
    provenance: ExecutionProvenance | None = None
    # T185 (DESIGN-T183 A2). `None` means NOT MEASURED — a funnel built outside `run_pipeline`,
    # or a run whose ranker never ran — never a run whose gates all decided on tenant data.
    tenant_assumptions: TenantAssumptionReport | None = None
    # D-683. `None` means NOT MEASURED -- a funnel built outside `run_pipeline`. A run whose share
    # was off or inert carries a report that says so (`state`), which is not the same as `None`.
    direct_share: DirectShareReport | None = None
    # T317. `None` means NOT RECORDED -- a funnel built outside `run_pipeline`, or written before
    # this existed -- never a store of 0 bytes.
    store_size: StoreSize | None = None
    # T361. Collection cost per funnel section, in the order collected. `None` means NOT
    # MEASURED (a funnel built outside the collector, or stored before this existed), which is a
    # different statement from `()`. The writing of the artifact itself cannot be in here for
    # the reason `stage_durations` leaves out its own file: it happens after this is fixed.
    section_timings: tuple[SectionTiming, ...] | None = None

    @property
    def instrumented_stages(self) -> tuple[Stage, ...]:
        return tuple(stage for stage in self.stages if stage.instrumented)

    @property
    def unreconciled(self) -> tuple[Stage, ...]:
        return tuple(stage for stage in self.instrumented_stages if stage.reconciled is False)

    @property
    def disagreements(self) -> tuple[CrossCheck, ...]:
        return tuple(check for check in self.cross_checks if not check.agrees)

    @property
    def unattributable(self) -> tuple[SourceTotal, ...]:
        """Totals the per-board sweep could not account for.

        Today that means exactly one thing: a `resume_tailored` ARTIFACT this run counted that
        resolves to no board. Postings are NOT checked — a posting belonging to no board is
        unreachable, and the total that claimed to check it was deleted for being unfailable
        (D-028). Gate P0 asks which source produced each lead, so the artifact side is the part
        that matters.
        """
        return tuple(total for total in self.source_totals if not total.agrees)

    @property
    def reconciles(self) -> bool:
        """Gate P0's "reconciles to 100%": every instrumented stage balances, both independent
        recounts agree with what the pipeline reported, and every `resume_tailored` artifact
        this run counted resolves to a board. Note the last clause covers ARTIFACTS only; no
        posting-level attribution check exists, because one cannot fail (D-028)."""
        return not self.unreconciled and not self.disagreements and not self.unattributable

    @property
    def rules_missing_abstain(self) -> int:
        """Gate P0 requires abstain for EVERY rule; the catalog enumeration guarantees a row
        for each, so this is 0 unless the catalog itself failed to load."""
        return 0 if self.abstain.rules else 1


def _dedup_stage(dedup: DedupSweep | None) -> Stage:
    """The `dedup` stage, populated from the corpus-wide sweep the funnel already runs.

    This stage reported `entered: null, advanced: null` and the note "this stage counts
    nothing" for the whole of P0–P6, so no run could show from its own artifact whether dedup
    was working. The sweep it now reports on is not new — `count_by_source` has run it every
    run to compute per-source `unique` — only its counts were being thrown away.

    **Three states, kept apart.** The sweep did not run (`None`); it ran and found the
    backfill incomplete (`complete=False`); it ran and measured. The first two both report
    `entered`/`advanced` as null, because in neither case is "how many postings entered
    grouping" a known number — but they say WHY separately, and neither is ever reported as
    zero duplicates, which is the opposite claim.

    **`derived`.** `advanced` is `entered` minus the suppressions, so the identity balances by
    construction and the tick beside it proves nothing. Labelled as such rather than presented
    as a passing reconciliation — see the module docstring's second load-bearing property.

    **`dedup_detail` is beside the drop, never inside it.** `suppressing_redundant` is what the
    suppressing keys collide on before `core/dedup._verify_quad` re-checks the underlying
    strings, so it is an upper bound on `suppressed` and the gap between them is the verifier's
    refusals. The `candidate_redundant_*` entries are the audit-only kinds' bounds (D-327):
    `company_title_location` spans genuinely different jobs — 6 true duplicates in a
    hand-adjudicated 30-group sample on 2026-08-28 — and nothing in it is suppressed. Adding
    either to `dropped` would assert a suppression that never happened.
    """
    if dedup is None or not dedup.complete:
        return Stage(
            name="dedup",
            entered=None,
            advanced=None,
            note=(
                "NOT INSTRUMENTED — the duplicate sweep did not run this run, so how many "
                "postings entered grouping is unknown. Reported as unmeasured rather than as "
                "zero duplicates, which is the opposite claim."
                if dedup is None
                else "NOT INSTRUMENTED — identities are INCOMPLETE: at least one open posting "
                "carries no row at the current IDENTITY_ALGORITHM_VERSION, so grouping would "
                "measure the backfill rather than the corpus. This is the designed state right "
                "after a version bump; `boardwatch identities backfill` clears it. Reported as "
                "unmeasured rather than as zero duplicates."
            ),
        )
    assert dedup.entered is not None and dedup.suppressed is not None  # narrowed by complete
    assert dedup.suppressing_groups is not None and dedup.candidate_redundant is not None
    assert dedup.suppressing_redundant is not None
    return Stage(
        name="dedup",
        entered=dedup.entered,
        advanced=dedup.entered - dedup.suppressed,
        drops=(
            Drop(
                reason="suppressed_duplicate",
                count=dedup.suppressed,
                note=(
                    "grouped onto a surviving posting by a SUPPRESSING identity kind and "
                    "re-verified against the underlying strings. Corpus-wide, over every open "
                    "posting — not the ranker's bounded pass, whose own count is the "
                    "shortlist stage's `hidden_duplicate`"
                ),
            ),
        ),
        derived=True,
        # D-327: the audit-only kinds' counts are upper bounds, so they are never folded in.
        note=(
            "Every OPEN posting, grouped by identity. `entered` is the corpus the sweep saw; "
            "`advanced` is what survived suppression. The numbers beside this stage in "
            "`dedup_detail` are NOT drops: `suppressing_redundant` is what the suppressing "
            "keys collide on BEFORE the string re-verification, so it bounds `suppressed` "
            "from above and the difference is the verifier's refusals; every "
            "`candidate_redundant_*` is an audit-only kind's UPPER BOUND, which spans "
            "genuinely different jobs and suppresses nothing. Neither is folded in."
        ),
        dedup_detail={
            "suppressing_groups": dedup.suppressing_groups,
            "suppressing_redundant": dedup.suppressing_redundant,
            **{
                f"candidate_redundant_{kind}": count
                for kind, count in sorted(dedup.candidate_redundant.items())
            },
        },
    )


def _lane_cross_checks(
    lanes: Sequence[LaneReport], captures: LaneCaptureCounts | None
) -> tuple[CrossCheck, ...]:
    """T191: each lane's self-report against the store's recount of the same deliverable.

    One `persisted_new` row per lane that REPORTED — a lane that did not run has no row, and
    absent is not zero. The `board_scans` row is ONE across all lanes, as T191 shipped it; the
    lanes' snapshot counts sum exactly to its `scan_kind='lane'` rows. Omitted when any lane's
    snapshot count was not measured. A run with any lane row naming no lane (pre-T199) is attributed
    by admission alone, and each `persisted_new` note says so.
    """
    if captures is None or not lanes:
        return ()
    attribution = (
        "a scan_kind='lane' board_scans row for the run naming this lane"
        if captures.attributed_by_row
        else "a scan_kind='lane' board_scans row for the run (ATTRIBUTED BY ADMISSION ONLY: at "
        "least one of this run's lane rows names no lane, so a company two lanes admitted and one "
        "landed is credited to both)"
    )
    rows = tuple(
        CrossCheck(
            name=f"lane:{lane.name}:persisted_new",
            in_memory=len(lane.persisted_new),
            from_store=captures.first_captures.get(lane.name, 0),
            note=(
                "the lane's admitted-and-landed companies vs the admitted companies the store "
                f"shows FIRST captured this run: {attribution}, none in an earlier run, and a "
                "posting whose `new` event carries this run"
            ),
        )
        for lane in lanes
    )
    snapshots = [lane.snapshots for lane in lanes]
    if any(count is None for count in snapshots):
        return rows
    return (
        *rows,
        CrossCheck(
            name="lanes:board_scans",
            in_memory=sum(count for count in snapshots if count is not None),
            from_store=captures.scan_rows,
            note=(
                "snapshots the lanes say they applied vs board_scans rows with scan_kind='lane' "
                "for this run, summed over every lane"
            ),
        ),
    )


def _direct_share_cross_checks(
    report: DirectShareReport | None,
    *,
    shortlist: ShortlistCounts | None,
    liveness: LivenessCheck,
    gate: GateCounters | None,
    projection: ProjectionCounters | None,
    execution_deferred: int,
    tailor_failed: int,
    delivered_rows: int,
    delivered_from_store: tuple[int, int] | None,
) -> tuple[CrossCheck, ...]:
    """D-683: each direct-share step total against the counter the funnel already keeps for it.

    `in_memory` is the attribution's total over every tier and route; `from_store` is the stage
    counter, which was incremented at the same site by separate code, so a drop recorded against
    the wrong step, or not at all, disagrees here. The route and tier split has no second counter
    to compare with, so it is held by `direct_share:unaccounted` (a lead filed under the wrong
    tier or route leaves its own bucket short) and, for delivery, by the artifact recount.
    Absent unless the share was measured: an off or inert share has nothing to compare.
    """
    if report is None or not report.measured or shortlist is None:
        return ()

    def check(name: str, in_memory: int, from_store: int, note: str) -> CrossCheck:
        return CrossCheck(
            name=f"direct_share:{name}", in_memory=in_memory, from_store=from_store, note=note
        )

    pre_interleave = (
        shortlist.skipped_not_new + shortlist.hidden_hard_filter + shortlist.hidden_non_swe
        + shortlist.hidden_zero_signal + shortlist.hidden_over_seniority
        + shortlist.hidden_ineligible
    )
    checks = [
        check(
            "entered",
            report.total("direct", "entered") + report.total("non_direct", "entered"),
            shortlist.considered - pre_interleave,
            "leads handed to the interleave vs the ranker's considered count less every drop "
            "that happens before it",
        )
    ]
    for step, counter in RANKER_STEP_COUNTER.items():
        in_memory = report.step_total(step)
        note = f"leads removed at `{step}` vs the shortlist counter `{counter}`"
        if step == "capped_by_top_n":
            # The funnel folds the post-gate cut into the same counter (see `beyond_slate`).
            in_memory += report.step_total("beyond_slate")
            note = (
                "leads removed at `capped_by_top_n` and `beyond_slate` vs the shortlist counter "
                "`hidden_below_cutoff`, which holds both"
            )
        checks.append(check(step, in_memory, getattr(shortlist, counter), note))
    if "withheld_not_live" in report.steps:
        checks.append(check(
            "withheld_not_live", report.step_total("withheld_not_live"), liveness.dead or 0,
            "leads withheld as gone vs the liveness sweep's `dead`",
        ))
    if "rejected_by_live_text" in report.steps:
        checks.append(check(
            "rejected_by_live_text", report.step_total("rejected_by_live_text"),
            liveness.rejected_by_live_text or 0,
            "leads the rules rejected on their live page vs the liveness block's count",
        ))
    if "gate_rejected" in report.steps and gate is not None:
        checks.append(check(
            "gate_rejected", report.step_total("gate_rejected"), gate.ineligible,
            "leads the final judge rejected vs the gate's `ineligible`",
        ))
    checks.append(check(
        "execution_deferred", report.step_total("execution_deferred"), execution_deferred,
        "leads deferred for changed execution inputs vs the stage drop of the same name",
    ))
    if "projection_failed" in report.steps and projection is not None:
        checks.append(check(
            "projection_failed", report.step_total("projection_failed"),
            sum(drop.count for drop in projection.drops),
            "leads whose projection failed vs the projection stage's drops, every outcome",
        ))
    checks.append(check(
        "tailor_failed", report.step_total("tailor_failed"), tailor_failed,
        "leads that failed tailoring vs the tailor stage's `tailor_failed`",
    ))
    delivered = report.total("direct", "delivered") + report.total("non_direct", "delivered")
    checks.append(check(
        "delivered", delivered, delivered_rows,
        "leads delivered vs this run's `resume_tailored` rows",
    ))
    if delivered_from_store is not None:
        checks.append(check(
            "delivered_direct",
            report.total("direct", "delivered")
            + report.relinked_to_direct - report.relinked_off_direct,
            delivered_from_store[0],
            "direct leads delivered, plus those a link step re-routed after ranking "
            "(`relinked`), vs the delivered leads' stored links, each routed afresh through the "
            "same `is_direct_auto`",
        ))
    checks.append(check(
        "unaccounted", report.unaccounted, 0,
        "leads in no step and not delivered, summed over tiers and routes as magnitudes",
    ))
    return tuple(checks)


def build_run_funnel(
    *,
    run_id: int,
    started_at: datetime | None,
    finished_at: datetime | None,
    manifest: RunManifest,
    scan: ScanContext,
    corpus: CorpusCounts,
    shortlist: ShortlistCounts | None,
    sources: Sequence[SourceOutcome],
    leads: Sequence[Lead],
    tailor_failed: int,
    execution_deferred: int = 0,
    execution_deferred_after_projection: int = 0,
    tailored_artifacts: TailoredArtifactCounts,
    marked_applied: int,
    stub_postings: int,
    # Omitted means UNMEASURED, never "0 dead" — a caller that forgets gets the honest report
    # rather than a clean liveness result it never took.
    liveness: LivenessCheck | None = None,
    # P5a. `None` means `--project` was NOT passed, so there is no `projection` stage at all —
    # not a stage of zeros, which would claim projection ran and dropped nothing. The caller
    # decides this from `summary.projection_availability is None`, never from the counter being
    # empty: a projected run legitimately has an empty counter (the preflight refused, or every
    # shortlisted lead was withheld as gone).
    projection: ProjectionCounters | None = None,
    # Read from the store, and only meaningful alongside `projection`. Compared against the LEADS
    # rather than against the projection stage's `advanced` — see the cross-check's note below.
    projected_lineage_rows: int = 0,
    rewrite_rows: Sequence[dict[str, object]],
    unattributed_evaluations: int,
    abstain: AbstainReport,
    coverages: Sequence[CoverageReport | None] = (),
    # D-274, and NOT built here: the caller loads it once and hands the same object to the
    # morning artifact too. `held` is a live count with no run dimension, so two loads
    # seconds apart can disagree, and one run's two artifacts must not.
    board_coverage: BoardCoverageReport | None = None,
    # D7. One entry per lane that returned a result; `()` is the default and means no lane ran,
    # which is what every run emits until `settings.lanes_enabled` names one. Unlike
    # `projection` there is no omission hazard to guard against here: a lane report cannot
    # change what any stage claims, so an omitted list and a genuinely empty one describe the
    # same artifact.
    lanes: Sequence[LaneReport] = (),
    # T191. The store's recount of what the lanes landed, read by the caller. `None` means it
    # was not read, and no lane cross-check is emitted rather than one against a zero.
    lane_captures: LaneCaptureCounts | None = None,
    # D-325. Omitted means the sweep did not run and the section reports itself UNMEASURED,
    # never zero — the same omission direction as `liveness` above.
    death_probe: DeathProbeReport | None = None,
    # T96. Omitted means the Greenhouse application-form sweep did not run and the section
    # reports itself UNMEASURED, never zero — the same omission direction as `death_probe`.
    form_questions: FormQuestionSweep | None = None,
    resume_sweep: ResumeSweepCounts | None = None,
    # P6. Omitted means the sweep did not run at all, and the `dedup` stage says so rather than
    # reporting zero duplicates — the same omission direction as `liveness` and `death_probe`.
    # A sweep that ran over an incomplete backfill is a DIFFERENT state and carries
    # `complete=False`, which the stage also reports as unmeasured but for a stated reason.
    dedup: DedupSweep | None = None,
    # T42. Omitted means the gate was not armed this run, and the section says so rather than
    # reporting zero judged — the same omission direction as `death_probe` above.
    gate: GateCounters | None = None,
    # T110. Omitted means the final-lane cohort was not read, and the section reports itself
    # UNMEASURED rather than zero — the same omission direction as `gate` above.
    apply_lane: ApplyLaneCohort | None = None,
    # Omitted means the buried population was not read, and the section says so.
    buried: BuriedLeads | None = None,
    # Omitted means the run was NOT timed, and the section says so rather than reporting a
    # stageless run — the same omission direction as `liveness` and `death_probe` above.
    stage_durations: Sequence[StageDuration] | None = None,
    # T137. Omitted means drift was NOT MEASURED and provenance NOT RECORDED, and both sections
    # say so — the same omission direction as `stage_durations` above.
    identity_drift: Sequence[str] | None = None,
    provenance: ExecutionProvenance | None = None,
    # T185. Omitted means NOT MEASURED, and the section says so.
    tenant_assumptions: TenantAssumptionReport | None = None,
    # D-683. Omitted means NOT MEASURED. `delivered_direct_from_store` is (direct, non-direct)
    # delivered leads recounted from their stored links, `None` when it was not read.
    direct_share: DirectShareReport | None = None,
    delivered_direct_from_store: tuple[int, int] | None = None,
    # T317. Omitted means NOT RECORDED, and the section says so.
    store_size: StoreSize | None = None,
    errors: Sequence[str] = (),
    board_moves: Sequence[str] = (),
    fatal: str | None = None,
) -> RunFunnel:
    """Assemble the funnel from counts. Pure: no engine, no clock, no filesystem."""
    # Normalized once, before the stages: the tailor stage needs `dead` to account for the leads
    # liveness withheld, and an unprobed run must contribute 0 there rather than crash on None.
    liveness = liveness or LivenessCheck(checked=None, dead=None, unknown=None)
    verdicts = dict(corpus.by_verdict)
    eligible = verdicts.pop("eligible", 0)
    ineligible = verdicts.pop("ineligible", 0)
    abstained = verdicts.pop(STORED_ABSTAIN_VERDICT, 0)
    # Anything the CHECK constraint does not currently allow. Carried rather than dropped so
    # that widening the constraint cannot make rows vanish from the verdict stage and quietly
    # shrink its denominator — the same guard `RuleAbstain.other` exists for.
    other_verdicts = sum(verdicts.values())

    tailored = len(leads)
    with_pdf = sum(1 for lead in leads if lead.pdf_built)
    # T43/B2 (D-477): a review-lane lead is DELIVERED (counted in `tailored`, above) but never
    # attempted a render, so it must not count against the `pdf` stage below the way a real
    # tailor failure would — that stage measures whether tailoring the leads it entered ACTUALLY
    # produced a PDF, and a review lead entered no render at all.
    apply_lane_tailored = sum(1 for lead in leads if not lead.pending_tailor)
    # T60. The other side of that split. These leads are DELIVERED — they are inside `tailored`
    # above — but they never reached projection, because the lane split runs before the tailor
    # loop. They are a named drop on the projection stage and an entrant on the tailor stage.
    routed_to_review = tailored - apply_lane_tailored

    if shortlist is None:
        # The ranker never ran: a fatal scan outage or a missing profile returns before it. Its
        # considered population is therefore UNKNOWN, and per this module's first rule that is
        # reported as None. Reporting 0 in / 0 out with derived=False would assert the opposite
        # — that the ranker ran, considered nothing and accounted for everything — and would put
        # `shortlist` in the artifact's list of stages whose balance could actually have failed.
        shortlist_stage = Stage(
            name="shortlist",
            entered=None,
            advanced=None,
            note=(
                "NOT INSTRUMENTED. No shortlist counts were recorded for this run, so how many "
                "postings the ranker considered is unknown and is reported as unmeasured rather "
                "than as zero. **Why** is not asserted here: it is whatever the FATAL line and "
                "the Errors section below say, and on an aborted run this stage cannot know. An "
                "earlier version named a missing profile or a scan outage, which fabricated a "
                "cause on any run that crashed for some third reason."
            ),
        )
    else:
        shortlist_stage = Stage(
            name="shortlist",
            # The RANKER's own considered population, not the verdict stage's `eligible`. Those
            # are different sets and subtracting one from the other is what an earlier version
            # did: `eligible` spans every open posting's verdict, while the ranker's counters
            # cover only postings that reached it, and it hides on criteria the verdict stage
            # knows nothing about. With `ineligible` currently 0 store-wide `eligible` happens
            # to dominate, but the moment P2 makes `ineligible` reachable the remainder would
            # go negative and Gate P0's headline metric would read FAILED for a benign reason.
            entered=shortlist.considered,
            advanced=shortlist.shortlisted,
            drops=(
                Drop(
                    reason="skipped_not_new",
                    count=shortlist.skipped_not_new,
                    note="narrowed away by --new; a scoping choice, not a rejection",
                ),
                Drop(
                    reason="hidden_hard_filter",
                    count=shortlist.hidden_hard_filter,
                    note=(
                        "excluded title; ALSO a non-US location, or a non-US job-ad "
                        "convention on the title, when location_filter_mode is `hard` "
                        "(not the default). Drain with `top --include-hard-filter`, which "
                        "names the clause and the text that vetoed each row"
                    ),
                ),
                Drop(reason="hidden_non_swe", count=shortlist.hidden_non_swe,
                     note="title role gate"),
                Drop(
                    reason="zero_signal_uncertain",
                    count=shortlist.hidden_zero_signal,
                    note=(
                        "role unrecognised and the job description yielded no recognised "
                        "requirement terms, or fewer than 3 under a title with no technical "
                        "word, so there is nothing to tailor to; drain with "
                        "`top --include-zero-signal`"
                    ),
                ),
                Drop(
                    reason="hidden_over_seniority",
                    count=shortlist.hidden_over_seniority,
                    note=(
                        "title seniority above target band; "
                        "drain with `top --include-over-seniority`"
                    ),
                ),
                Drop(reason="hidden_ineligible", count=shortlist.hidden_ineligible),
                Drop(
                    reason="hidden_duplicate",
                    count=shortlist.hidden_duplicate,
                    note="provable exact_quad duplicate; drain with `top --include-duplicates`",
                ),
                Drop(
                    reason="hidden_slate_cap",
                    count=shortlist.hidden_slate_cap,
                    note=(
                        "same company, title and byte-identical JD as a lead already in the "
                        "queue or on this run's slate; deferred, not suppressed — inspect with "
                        "`top --include-slate-cap`"
                        + (
                            f" ({shortlist.slate_cap_standing} waiting on a lead already in "
                            "the queue, which drains only when the owner applies to or skips "
                            "it; the rest return next run)"
                            if shortlist.slate_cap_standing
                            else ""
                        )
                    ),
                ),
                Drop(
                    reason="hidden_cluster_cap",
                    count=shortlist.hidden_cluster_cap,
                    note=(
                        "one company, title and location had already taken its allowance of "
                        "this slate's slots (top_cmd.CLUSTER_CAP_PER_KEY) — a single opening "
                        "written several ways, deferred so it cannot take the day. NOT a "
                        "duplicate claim and nothing is dropped: no `seen` row is written, so "
                        "it returns on the next run. Inspect with `top --include-cluster-cap`"
                    ),
                ),
                Drop(
                    reason="hidden_lane_copy",
                    count=shortlist.hidden_lane_copy,
                    # D-498 rules (a) and (b).
                    note=(
                        "an aggregator lane's copy of a job this slate already carries under "
                        "the same `cross_host` group. The survivor is "
                        "the EMPLOYER'S OWN board posting where one exists — on this slate or "
                        "standing in the queue, and its JD is the canonical one — and otherwise "
                        "the highest-ranked LANE copy, which is the weaker claim of the two; "
                        "`lane_copy_of` on the row says which. A never-delivered lane copy is also "
                        "dropped when a copy of the same group was DELIVERED in an earlier run and "
                        "is still open and unreported, applied or not (the delivered-twin rule). "
                        "No identity claim is made and no board posting can ever be dropped; no "
                        "`seen` row is written, so a dropped copy returns once the survivor is "
                        "applied to, skipped or closed — or, under the delivered-twin rule, once "
                        "every delivered copy is closed or reported. Inspect with "
                        "`top --include-lane-copy`"
                    ),
                ),
                Drop(
                    reason="hidden_requisition_twin",
                    count=shortlist.hidden_requisition_twin,
                    # D-654.
                    note=(
                        "the same employer requisition, read from the posting URL, as a posting "
                        "delivered and still open and unreported, as one applied to, or as one "
                        "already on this slate. Reaches board copies too: one Oracle "
                        "requisition on two career sites. No `seen` row is written, so a held "
                        "posting returns once every delivered holder is closed or reported; an "
                        "applied requisition holds for good. Also an aggregator copy whose "
                        "every open employer-board posting of that requisition reads ineligible"
                    ),
                ),
                Drop(
                    reason="hidden_application_limit",
                    count=shortlist.hidden_application_limit,
                    note=(
                        "the job's own text limits how many of its employer's jobs one person may "
                        "apply to, and the owner's applications and waiting leads already use "
                        "every place. No `seen` row is written, so it ranks again when a waiting "
                        "lead is skipped or closes, or when the stated period passes"
                    ),
                ),
                Drop(
                    reason="hidden_shared_ad",
                    count=shortlist.hidden_shared_ad,
                    note=(
                        "an aggregator ad whose text was posted under five or more company names, "
                        "so the employer is probably not real. No `seen` row is written, so it "
                        "ranks again if its text changes or the other names stop carrying it"
                    ),
                ),
                Drop(
                    reason="hidden_dormant_board",
                    count=shortlist.hidden_dormant_board,
                    note=(
                        "an old job on a watched board that has posted, changed or gained nothing "
                        "for `dormant_board_days`. No `seen` row is written, so it ranks again "
                        "when the board is used again; raise the setting to see them sooner"
                    ),
                ),
                Drop(
                    reason="hidden_applied",
                    count=shortlist.hidden_applied,
                    note=(
                        "the job already carries a submitted application; drain with "
                        "`top --include-applied`, or release it with "
                        "`track status <id> withdrawn`"
                    ),
                ),
                Drop(
                    reason="hidden_handled",
                    count=shortlist.hidden_handled,
                    note=(
                        "an owner hold or live ledger disposition: built, refused, or surfaced "
                        "inside its seen TTL; drain with `top --include-handled` or "
                        "`ledger reopen`; owner holds require `ledger release-hold`"
                    ),
                ),
                Drop(
                    reason="capped_by_top_n",
                    count=shortlist.hidden_below_cutoff,
                    note="cleared every filter and was beaten only by rank",
                ),
            ),
            # NOT derived. `entered` is the ranker's own row count, measured independently of
            # the drop counters above, so this identity can genuinely fail — it is the stage
            # P0 item 3 turned from bookkeeping into evidence, and it is what catches a new
            # bucket added to the ranker but not mirrored here.
            derived=False,
            # B5 — additive, diagnostic, NOT part of the identity above (see the field's own
            # docstring on `Stage`). `unexplained` can be non-zero on a healthy day: it counts
            # candidates that were DELIVERED, not just ones that were suppressed.
            run_scoped_attribution={
                "judged": shortlist.judged_this_run,
                "handled": shortlist.handled_this_run,
                "applied": shortlist.applied_this_run,
                "duplicate": shortlist.duplicate_this_run,
                "dead": shortlist.dead_this_run,
                "unexplained": (
                    shortlist.judged_this_run
                    - shortlist.handled_this_run
                    - shortlist.applied_this_run
                    - shortlist.duplicate_this_run
                    - shortlist.dead_this_run
                ),
            },
            note=(
                "The ranker's whole considered population. NOT a continuation of `verdict` — "
                "the two count different populations, so the numbers here will not match it. "
                "Every exit is counted where the posting actually leaves. "
                "REPORTED HERE AND NOT AS DROPS, because both count postings that PASSED and "
                "are therefore already inside `advanced` — a `Drop` would subtract them a "
                "second time and this stage would stop reconciling: "
                f"`uncertain_band`: {shortlist.uncertain_band} (the seniority gate met a level "
                "token it could not resolve — no scheme bound for the company, or a rung "
                "outside the bound one — and passed the posting through); "
                f"`band_tokens_seen_while_inert`: "
                f"{shortlist.band_tokens_seen_while_inert} (titles carrying a seniority signal "
                "while the gate was off, i.e. `target_seniority_band: any`); "
                f"`signal_unmeasured`: {shortlist.signal_unmeasured} (titles with no role "
                "signal whose body the zero-signal rule could not read — no extraction row at "
                "the current taxonomy version, or a JD body that was empty — so it declined to "
                "fire and passed the posting through unfiltered). A non-zero value here is the "
                "ONLY thing in this artifact that tells `zero_signal_uncertain: 0` apart from a "
                "gate that never got the input it reads; "
                f"`role_unmeasured`: {shortlist.role_unmeasured} (postings the role gate could "
                "not classify because there is no role taxonomy — "
                "missing_profile_field:role_taxonomy — passed through unclassified); "
                f"`beyond_slate`: {shortlist.beyond_slate} (inside `capped_by_top_n`: ranked "
                "deeper than the delivered slate by `gate.depth` or `slate_ceiling`, then cut "
                "after liveness and the gate)."
            ),
        )

    # The leads liveness withheld. ONE object, used by whichever stage is the ranker's successor:
    # the `tailor` stage on an authored run, the `projection` stage on a projected one. It has to
    # move with the chain — the withheld leads left the funnel between the shortlist and whatever
    # came next, and a bucket that belongs to no stage is a lead counted in none.
    withheld_drop = Drop(
        reason="withheld_not_live",
        count=liveness.dead or 0,
        # P6 item 6.
        note=(
            "re-fetched immediately before the render and answered 404/410, so it "
            "never entered the tailor loop. NOT a render failure — a "
            "third terminal state, which is why it is its own bucket"
        ),
    )
    # T453. Moves with the chain as `withheld_drop` does. ABSENT when nothing was probed.
    live_text_drops: tuple[Drop, ...] = (
        ()
        if liveness.rejected_by_live_text is None
        else (
            Drop(
                reason="rejected_by_live_text",
                count=liveness.rejected_by_live_text,
                note=(
                    "open, but the rules reject the text its page carries today, so it never "
                    "entered the tailor loop; the next eligibility pass writes that verdict"
                ),
            ),
        )
    )
    deferred_before = () if execution_deferred == execution_deferred_after_projection else (Drop(
        reason="execution_deferred",
        count=execution_deferred - execution_deferred_after_projection,
        note="Current execution inputs changed or could not be read; no disposition earned.",
    ),)
    deferred_after = () if not execution_deferred_after_projection else (Drop(
        reason="execution_deferred",
        count=execution_deferred_after_projection,
        note="Projection finished; inputs changed before tailoring. Projection artifacts retained.",
    ),)
    # T60 — the judge's own terminal state (T42, D-483): the leads `run_gate_stage` persisted
    # `ineligible` against a quoted span and removed from the slate, before the lane split. ONE
    # object, moving between the ranker's two possible successors exactly as `withheld_drop`
    # above does — the projection stage on a projected run, the tailor stage on an authored one.
    #
    # `gate.ineligible` rather than `len(summary.gate_excluded_ids)`, which the runner uses for
    # the same population: `apply_gate_verdicts` increments the count and appends the label in
    # the SAME branch of the SAME loop iteration, so the two are equal for every input and
    # threading the ids through would be a second parameter for a number this already has.
    #
    # ABSENT, not 0, when the gate was not armed — `gate_to_dict`'s own split: a gate that never
    # ran and a gate that judged and rejected nobody are different facts.
    gate_drops: tuple[Drop, ...] = (
        ()
        if gate is None
        else (
            Drop(
                reason="gate_rejected",
                count=gate.ineligible,
                note=(
                    "the final eligibility judge decided ineligible, the verdict carried a span "
                    "quoted from the frozen JD, and the stage dropped the lead before the lane "
                    "split. A FIFTH terminal state — not a render failure and not withheld as "
                    "gone, which is why it is its own bucket"
                ),
            ),
        )
    )
    # T60 — the review lane (T43), and the ONE bucket in this artifact that is not a loss. It
    # belongs to the projection stage alone: that is the stage these leads bypassed, and on an
    # authored run there is nothing to bypass, so they are simply inside the tailor stage's
    # `advanced` there and naming a bucket would subtract a lead that was delivered.
    review_lane_drop = Drop(
        reason="routed_to_review_lane",
        count=routed_to_review,
        note=(
            "DELIVERED, not lost. A review-lane lead gets its folder, its JD, its apply link "
            "and its `resume_tailored` row with no render at all, so it bypassed "
            "projection entirely and RE-ENTERS the tailor stage below, where it is counted in "
            "both `entered` and `advanced`"
        ),
    )
    # P5a — present only on a `--project` run, and NOT INSTRUMENTED when the ranker never ran, for
    # the same reason the shortlist and tailor stages are: the preflight refuses before ranking, so
    # how many leads projection would have attempted is unknown rather than zero.
    projection_stage: Stage | None = None
    if projection is not None:
        projection_stage = Stage(
            name="projection",
            entered=None if shortlist is None else shortlist.shortlisted,
            advanced=None if shortlist is None else projection.projected,
            drops=(
                ()
                if shortlist is None
                else (withheld_drop, *live_text_drops, *gate_drops, review_lane_drop,
                      *deferred_before, *projection.drops)
            ),
            # NOT derived. Every drop is counted where the lead actually leaves — one increment at
            # the raise site inside the loop — so this identity can genuinely fail, and it is what
            # catches a projection exit added without a counter. Do not let arithmetic masquerade
            # as verification: no bucket here is the remainder of the others.
            derived=False,
            note=(
                "NOT INSTRUMENTED. `--project` was passed but the ranker never ran, so how many "
                "leads projection would have attempted is unknown and is reported as unmeasured "
                "rather than as zero. **Why** is whatever the FATAL line above says — this stage "
                "cannot know which cause fired."
                if shortlist is None
                else "Every SHORTLISTED lead, and what the bundle's projection made of it. "
                "Entered at the ranker's shortlist rather than at the leads projection actually "
                "attempted, so the leads liveness withheld, the leads the final eligibility "
                "judge rejected and the leads the lane split routed to review all keep a named "
                "bucket here instead of vanishing between two stages — nothing projected any of "
                "them, and none of them is a projection failure. `routed_to_review_lane` is the "
                "one bucket here that is not a loss: those leads were DELIVERED and re-enter at "
                "the tailor stage below. Every remaining drop is named by the "
                "`ProjectionLeadOutcome` the pipeline counted for ONE lead, and an outcome no "
                "lead reached is ABSENT rather than reported as 0. `not_attempted` is the one "
                "bucket that names no cause: a RUN-scoped fault stopped the stage, and those "
                "leads never got a turn — the cause is on the FATAL line, once, for the run. "
                "None of them is a tailor "
                "failure: the tailor stage never ran for these leads, and folding them into "
                "`tailor_failed` would both make that count a lie and hide the loss under a "
                "reason naming the wrong stage."
            ),
        )

    stages = (
        _dedup_stage(dedup),
        Stage(
            name="corpus",
            entered=corpus.open_postings,
            advanced=corpus.evaluated,
            drops=(
                Drop(
                    reason="no_current_evaluation",
                    count=corpus.no_current_evaluation,
                    note=(
                        "open posting with no version row, or whose current version has "
                        "never been judged under this profile+rules identity"
                    ),
                ),
            ),
            note="Head of the funnel: every OPEN posting in the store, not just those listed"
            " this run.",
        ),
        Stage(
            name="attribution",
            derived=True,
            entered=corpus.evaluated,
            advanced=corpus.judged_this_run,
            drops=(
                Drop(
                    reason="cache_hit_prior_run",
                    count=corpus.cache_hit_prior_run,
                    note="already judged by an earlier run; no evaluation row written now",
                ),
                Drop(
                    reason="cache_hit_unattributed",
                    count=corpus.cache_hit_unattributed,
                    # D-019.
                    note=(
                        "judged before run attribution existed (run_id IS NULL). Its own "
                        "bucket, never folded into the line above"
                    ),
                ),
            ),
            # D-016.
            note=(
                "This stage separates 'judged this run' from 'cache hit', which are the same "
                "number without run_id. DERIVED — the three buckets are a SQL partition of "
                "the very set `entered` counts, so this balance holds for every possible "
                "database state. The bucket VALUES are the information here; the tick is not."
            ),
        ),
        Stage(
            name="verdict",
            derived=True,
            entered=corpus.evaluated,
            advanced=eligible,
            drops=(
                Drop(reason="ineligible", count=ineligible),
                Drop(
                    reason="abstained",
                    count=abstained,
                    note=f"stored as verdict {STORED_ABSTAIN_VERDICT!r}; there is no 'abstain'"
                    " verdict in the schema",
                ),
                Drop(
                    reason="verdict_out_of_vocabulary",
                    count=other_verdicts,
                    note="impossible while the CHECK constraint holds; carried so widening it"
                    " cannot shrink this stage silently",
                ),
            ),
            note=(
                "DERIVED for the same reason as attribution: a GROUP BY over the set "
                "`entered` counts. The split is the information; the tick is not."
            ),
        ),
        shortlist_stage,
        *(() if projection_stage is None else (projection_stage,)),
        Stage(
            name="tailor",
            # On a projected run TWO paths merge here, and `entered` is their sum: what
            # PROJECTION advanced, read off `projection_stage.advanced` rather than recomputed so
            # the two can never drift apart, plus the review-lane leads, which bypassed the
            # projection stage and are its `routed_to_review_lane` drop. The withheld,
            # judge-rejected and projection-dropped leads never reached the tailor loop at all
            # and are accounted for in the stage above.
            #
            # None, not 0, for the same reason as the shortlist stage above: if the ranker never
            # ran, how many leads it would have handed over is unknown rather than zero.
            entered=(
                (None if shortlist is None else shortlist.shortlisted)
                if projection_stage is None
                else (
                    None
                    if projection_stage.advanced is None
                    else projection_stage.advanced + routed_to_review
                )
            ),
            advanced=tailored,
            drops=(
                Drop(reason="tailor_failed", count=tailor_failed),
                # Only when there is no projection stage to hold them. Keeping them here as well
                # would subtract those leads twice and report a healthy run as unbalanced.
                *(deferred_after if projection_stage is not None
                  else (withheld_drop, *live_text_drops, *gate_drops, *deferred_before)),
            ),
            note=(
                ""
                if projection_stage is None
                else (
                    # T43: the review lane.
                    "TWO paths merge here on a projected run: the leads projection advanced, "
                    "which arrive rendered, and the review-lane leads, which never entered "
                    "projection and arrive unrendered by design. `entered` is the sum of "
                    "the two, so a review lead is a named drop in the stage above AND an "
                    "entrant here rather than being counted in neither."
                )
            ),
        ),
        Stage(
            name="pdf",
            # T43/B2 (D-477): the denominator is APPLY-lane leads, not every delivered lead — a
            # pending-tailor review lead never entered a render, so it is not this stage's drop.
            entered=apply_lane_tailored,
            advanced=with_pdf,
            drops=(
                Drop(
                    reason="no_pdf",
                    count=apply_lane_tailored - with_pdf,
                    # D-006: the silent degrade to the `.tex` source.
                    note=(
                        "résumé source written but no PDF compiled — a quiet fall-back to the "
                        "`.tex` source"
                    ),
                ),
            ),
            derived=True,
        ),
        Stage(
            name="applied",
            # Rooted at `tailored`, not `with_pdf`. `marked_applied` is counted over every
            # tailored posting, so against `with_pdf` it can legitimately EXCEED what entered
            # — a lead that degraded to no PDF but whose job was already tracked — and the
            # clamped remainder would then report the stage as broken. Bounded by
            # construction here: the count is DISTINCT job ids drawn from these postings.
            entered=tailored,
            advanced=marked_applied,
            drops=(
                Drop(
                    reason="not_marked_applied",
                    count=tailored - marked_applied,
                    note="snapshot at write time; marking applied is a later manual act",
                ),
            ),
            derived=True,
        ),
    )

    cross_checks = (
        CrossCheck(
            name="tailored",
            in_memory=tailored,
            from_store=tailored_artifacts.rows,
            note="pipeline's lead objects vs resume_tailored rows carrying this run_id",
        ),
        CrossCheck(
            name="leads_with_pdf",
            in_memory=with_pdf,
            from_store=tailored_artifacts.with_pdf,
            note=(
                "pipeline's pdf_built flags vs json_extract(meta_json,'$.typst_pdf_built'). "
                "artifacts.uri is the .tex path either way, so a row count would not do"
            ),
        ),
        # P5a. Absent on an authored run — there, 0 lineage-bearing rows is correct and comparing
        # it against the leads would fail every time.
        *(
            ()
            if projection is None
            else (
                CrossCheck(
                    name="projected_leads",
                    # T60: the APPLY lane, not every delivered lead. A review-lane lead is
                    # delivered pending-tailor and `runner._deliver_pending_review_lead` writes
                    # its `resume_tailored` row with no `projection_kind` at all, so counting it
                    # here would make this check disagree on every run that routed one.
                    in_memory=apply_lane_tailored,
                    from_store=projected_lineage_rows,
                    note=(
                        "pipeline's APPLY-LANE leads vs resume_tailored rows carrying projection "
                        "lineage (meta_json '$.projection_kind'). A review-lane lead is delivered "
                        "with no render and writes no lineage, so it is on neither side. Counted "
                        "against the LEADS, not against "
                        "the projection stage's `advanced`: `advanced` counts leads whose "
                        "projection succeeded, and one of those can still fail the résumé gate "
                        "afterwards — which writes no artifact row at all, so `advanced` is this "
                        "plus `tailor_failed`. A disagreement means a lead on a projected run was "
                        "rendered from something other than the projection, or the lineage stopped "
                        "being recorded — neither of which the `tailored` row count above can see"
                    ),
                ),
            )
        ),
        *_lane_cross_checks(lanes, lane_captures),
        *_direct_share_cross_checks(
            direct_share,
            shortlist=shortlist,
            liveness=liveness,
            gate=gate,
            projection=projection,
            execution_deferred=execution_deferred,
            tailor_failed=tailor_failed,
            delivered_rows=tailored_artifacts.rows,
            delivered_from_store=delivered_direct_from_store,
        ),
    )

    # ONE total, not two. A per-board `eligible` total was shipped here and deleted after
    # review: it grouped the very same current-identity subquery the verdict stage counts, by a
    # NOT NULL foreign key, joined on a primary key — so its sum equalled the verdict stage's
    # `eligible` for every possible database state. That is the unfailable-assertion defect
    # D-023 exists to forbid, and it was labelled as evidence. Deleted rather than kept as
    # decoration, exactly as D-023 deleted the two `*_reconciles` properties.
    source_totals = (
        SourceTotal(
            name="leads",
            funnel=tailored_artifacts.rows,
            per_source=sum(item.leads for item in sources),
            note=(
                "resume_tailored ROWS for this run vs DISTINCT postings resolved to a board "
                "through posting_versions. Different shapes, so it can disagree: an artifact "
                "whose posting_version_id is NULL resolves to no board, and two artifacts for "
                "one posting in one run collapse to a single distinct posting. Neither is "
                "reachable through the normal tailor path, so treat this as a guard against a "
                "future writer, not as live evidence"
            ),
        ),
    )

    return RunFunnel(
        run_id=run_id,
        started_at=started_at,
        finished_at=finished_at,
        manifest=manifest,
        scan=scan,
        stages=stages,
        leads=tuple(leads),
        cross_checks=cross_checks,
        sources=tuple(sources),
        source_totals=source_totals,
        stub_rate=StubRate(open_postings=corpus.open_postings, stubs=stub_postings),
        liveness=liveness,
        fabrication=build_fabrication_counters(rewrite_rows),
        coverage=build_coverage_summary(coverages),
        abstain=abstain,
        unattributed_evaluations=unattributed_evaluations,
        errors=tuple(errors),
        board_moves=tuple(board_moves),
        fatal=fatal,
        board_coverage=board_coverage,
        lanes=tuple(lanes),
        death_probe=death_probe,
        form_questions=form_questions,
        resume_sweep=resume_sweep,
        gate=gate,
        apply_lane=apply_lane,
        buried=buried,
        stage_durations=None if stage_durations is None else tuple(stage_durations),
        identity_drift=None if identity_drift is None else tuple(identity_drift),
        tenant_assumptions=tenant_assumptions,
        provenance=provenance,
        direct_share=direct_share,
        store_size=store_size,
    )


def _watched_never_complete_markdown(
    rows: tuple[NeverCompleteBoard, ...] | None,
) -> list[str]:
    """The watched boards no liveness owner can retire, or that they were not measured.

    Rendered here rather than left to the JSON because the run log links the operator to THIS
    file: a key nobody reads is what let 16,510 stranded postings sit unnoticed while
    `boards_partial` was published every run.
    """
    if rows is None:
        return ["", "Watched boards that have never scanned `complete`: **not measured** this run."]
    if not rows:
        return ["", "Every watched board has recorded a `complete` scan at least once."]
    stranded = sum(row.open_postings for row in rows)
    return [
        "",
        f"**{len(rows)} watched board(s) have NEVER recorded a `complete` scan, and "
        f"{stranded} open posting(s) sit under them that nothing can retire.** *Absence "
        "closure needs a `complete` snapshot and the death sweep skips watched companies, so "
        "these postings have neither owner. Not a subset of the buckets above — those count "
        "this run's attempts; a board here may not have been attempted at all. Biggest first: "
        + ", ".join(f"`{row.board}` ({row.open_postings})" for row in rows)
        + ".*",
    ]


def _watched_stale_complete_markdown(
    rows: tuple[StaleCompleteBoard, ...] | None,
) -> list[str]:
    """The second liveness cohort: watched boards that have completed, but not lately (T126).

    Rendered immediately under T117's block because the two are read together and are disjoint —
    a board is in exactly one of them, or in neither. Banded rather than listed in full: this
    cohort is every watched board that has fallen a day behind, which is a different order of
    magnitude from T117's 8, and a list that long is not read.

    `None` / `()` carry T117's meanings unchanged: not measured this run, versus measured and
    every board fresh.
    """
    if rows is None:
        return [
            "",
            "Watched boards whose last `complete` scan is stale: **not measured** this run.",
        ]
    if not rows:
        return ["", "Every watched board recorded a `complete` scan on its last opportunity."]
    stranded = sum(row.open_postings for row in rows)
    out = [
        "",
        f"**{len(rows)} watched board(s) have completed a scan before but not within a day (on a "
        "head-scan provider, within its `full_sweep_nights`), and "
        f"{stranded} open posting(s) sit under them.** *Disjoint from the block above, which "
        "counts boards that have NEVER completed. Age alone does not mean dead and nothing is "
        "retired on it: a board here may simply be answering `304 Not Modified`. What the age "
        "measures is how long it has been since anything could have CLOSED a posting on it.*",
        "",
        "| last complete | boards | open postings |",
        "|---|---:|---:|",
    ]
    by_band = {label: [r for r in rows if r.band == label] for _, _, label in STALE_COMPLETE_BANDS}
    for _, _, label in STALE_COMPLETE_BANDS:
        band = by_band[label]
        out.append(f"| {label} | {len(band)} | {sum(r.open_postings for r in band)} |")
    named = rows[:NAMED_STALE_BOARDS]
    tail = "" if len(rows) == len(named) else f", and {len(rows) - len(named)} more"
    out += [
        "",
        "*Stalest first: "
        + ", ".join(
            f"`{row.board}` ({row.days_since_complete}d, {row.open_postings})" for row in named
        )
        + tail
        + ".*",
    ]
    return out


def _fetch_cost_markdown(rows: tuple[ProviderFetchCost, ...] | None) -> list[str]:
    """The per-provider fetch cost, or an explicit statement that it was not measured."""
    if rows is None:
        return ["", "Fetch cost: **not measured** this run."]
    if not rows:
        return ["", "Fetch cost: scanned, but **no board was timed**."]
    out = [
        "",
        "**Fetch wall clock by provider.** Sum of measured FETCH durations — NOT divided by "
        "`scan_workers`, so this is provider LATENCY, not the wall clock a new board adds. "
        "`board_scans` timestamps cannot answer this: they time the apply.",
        "",
        "| provider | boards | fetch seconds | mean latency | untimed |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in sorted(rows, key=lambda r: r.seconds, reverse=True):
        mean = row.mean_latency_seconds
        out.append(
            f"| `{row.provider}` | {row.boards} | {row.seconds:.1f} | "
            f"{'—' if mean is None else f'{mean:.2f} s'} | {row.untimed} |"
        )
    total = sum(r.seconds for r in rows)
    out.append(f"| **total** | {sum(r.boards for r in rows)} | **{total:.1f}** | | "
               f"{sum(r.untimed for r in rows)} |")
    return out


def _longest_chains(rows: tuple[HostFetchCost, ...]) -> list[HostFetchCost]:
    return sorted(rows, key=lambda r: (-r.span_seconds, r.host))[:HOST_COST_ROWS]


def _death_probe_cost_markdown(probe: DeathProbeReport | None) -> list[str]:
    """T344: where the sweep's time went, per kind and for the costliest hosts."""
    if probe is None:
        return []
    if probe.cost is None:
        return ["", "probe cost: **not measured** this run."]
    if not probe.cost:
        return ["", "probe cost: nothing was asked."]
    out = [
        "",
        "**Probe cost** (seconds inside each probe, pacing included; the sweep is serial):",
        "",
    ]
    for kind in sorted({r.kind for r in probe.cost}):
        rows = [r for r in probe.cost if r.kind == kind]
        asked = sum(r.asked for r in rows)
        seconds = sum(r.seconds for r in rows)
        out.append(
            f"- `{kind}`: {asked} asked in {seconds:.1f} s ({seconds / asked:.2f} s each) · "
            f"{sum(r.gone for r in rows)} gone · {sum(r.closed for r in rows)} closed"
        )
    if (early := probe.beside_scan) is not None:
        out.append(
            f"- beside the scan: {early.asked} LinkedIn page(s) asked, {early.taken} settled here "
            f"({early.seconds:.1f} s of `linkedin_guest` this stage did not wait for)"
        )
    shown = _costliest(probe.cost)[:10]
    out += [
        "",
        f"Costliest {len(shown)} of {len(probe.cost)} hosts:",
        "",
        "| kind | host | asked | seconds | gone | alive | unknown | closed |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    out += [
        f"| {r.kind} | `{r.host}` | {r.asked} | {r.seconds:.1f} | {r.gone} | {r.alive} | "
        f"{r.unknown} | {r.closed} |"
        for r in shown
    ]
    return out


def _host_cost_markdown(rows: tuple[HostFetchCost, ...] | None) -> list[str]:
    """The longest same-host chains, or an explicit statement that they were not measured."""
    if rows is None:
        return ["", "Host chains: **not measured** this run."]
    if not rows:
        return ["", "Host chains: scanned, but **no request was sent**."]
    shown = _longest_chains(rows)
    out = [
        "",
        f"**Longest host chains** ({len(shown)} of {len(rows)} hosts). Requests to one host are "
        "serial, so the scan cannot end before its longest chain. Span = first request to "
        "last; service and pacing are time holding the host; lock wait is summed over threads. "
        "Sends are physical (retries and redirects included); a request still in flight when "
        "the scan ended is in no sum, so its chain is unfinished.",
        "",
        "| host | requests | sends | in flight | span s | service s | pacing s | lock wait s "
        "| first request s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in shown:
        first = "" if row.first_request_seconds is None else f"{row.first_request_seconds:.0f}"
        out.append(
            f"| `{row.host}` | {row.requests} | {row.attempts} | {row.in_flight} | "
            f"{row.span_seconds:.1f} | {row.service_seconds:.1f} | {row.pace_seconds:.1f} | "
            f"{row.lock_wait_seconds:.1f} | {first} |"
        )
    return out


def _section_timings_markdown(rows: tuple[SectionTiming, ...] | None) -> list[str]:
    """What collecting each funnel section cost; nothing when the funnel was not timed."""
    if rows is None:
        return []  # the JSON says `null`; a direct builder's markdown has nothing to tabulate
    out = [
        "",
        "**Collection cost by funnel section.** The store reads and recounts that build "
        "each section, in the order they ran. Not part of the wall-clock table above: the funnel "
        "is built after that clock closed. The time spent rendering and writing this file is "
        "outside every number here.",
        "",
        "| section | seconds |",
        "|---|---:|",
    ]
    out += [f"| `{row.name}` | {row.seconds:.1f} |" for row in rows]
    out.append(f"| **total** | **{sum(row.seconds for row in rows):.1f}** |")
    return out


def _stage_durations_markdown(rows: tuple[StageDuration, ...] | None) -> list[str]:
    """Where the run's wall clock went, or an explicit statement that it was not timed."""
    if rows is None:
        return ["", "Stage wall clock: **not measured** this run."]
    if not rows:
        return ["", "Stage wall clock: timed, but **no stage boundary was reached**."]
    total = sum(row.seconds for row in rows)
    out = [
        "",
        "**Wall clock by stage.** Measured at stage BOUNDARIES, so a stage that returned "
        "early or raised is charged to the mark that follows it rather than dropped, and "
        "consecutive rows leave no gap between them. Rendered in the order the stages ran, "
        "never sorted by cost — reading order is what makes a gap visible.",
        "",
        "**The total is the run UP TO this artifact, not the whole process.** This file, the "
        "morning file and the delivery-queue sync are all written after the last mark — the "
        "funnel cannot contain its own duration — so they are outside every number below and "
        "the shares are of the total shown, not of wall-clock-to-exit.",
        "",
        "| stage | seconds | share |",
        "|---|---:|---:|",
    ]
    for row in rows:
        share = f"{100 * row.seconds / total:.1f}%" if total > 0 else "—"
        out.append(f"| `{row.name}` | {row.seconds:.1f} | {share} |")
    out.append(f"| **total** | **{total:.1f}** | |")
    return out


def _stage_json(stage: Stage) -> dict[str, object]:
    return {
        "name": stage.name,
        "entered": stage.entered,
        "advanced": stage.advanced,
        "drops": [
            {"reason": drop.reason, "count": drop.count, "note": drop.note}
            for drop in stage.drops
        ],
        "reconciled": stage.reconciled,
        "instrumented": stage.instrumented,
        "derived": stage.derived,
        "note": stage.note,
        "run_scoped_attribution": stage.run_scoped_attribution,
        "dedup_detail": stage.dedup_detail,
    }


def funnel_to_dict(funnel: RunFunnel) -> dict[str, object]:
    """The machine-readable half. Every stage keeps its drops; nothing is pre-summed away."""
    return {
        **({"fresh_hours": funnel.fresh_hours} if funnel.fresh_hours is not None else {}),
        "artifact_version": ARTIFACT_VERSION,
        "run_id": funnel.run_id,
        "started_at": funnel.started_at.isoformat() if funnel.started_at else None,
        "finished_at": funnel.finished_at.isoformat() if funnel.finished_at else None,
        "reconciles": funnel.reconciles,
        "fatal": funnel.fatal,
        "errors": list(funnel.errors),
        "board_moves": list(funnel.board_moves),
        "manifest": {
            "code_fingerprint": funnel.manifest.code_fingerprint,
            "config_hash": funnel.manifest.config_hash,
            "profile_facts_hash": funnel.manifest.profile_facts_hash,
            "profile_row_hash": funnel.manifest.profile_row_hash,
            "rules_hash": funnel.manifest.rules_hash,
            "status": funnel.manifest.status,
            "location_filter_mode": funnel.manifest.location_filter_mode,
            # T111. A SIXTH value, not a sixth component of any hash above it. null means the
            # funnel was built without one; a run that computed it always publishes it.
            "routing_hash": funnel.manifest.routing_hash,
            # T204. What each lead's `location_class` was read against; null when unrecorded.
            "target_countries": (
                None
                if funnel.manifest.target_countries is None
                else list(funnel.manifest.target_countries)
            ),
        },
        # T137. Beside `manifest`, not inside it: the manifest publishes exactly what it did, and
        # this says whether that END reading held for the whole run. `[]` held; `null` unmeasured.
        "identity_drift": (
            None if funnel.identity_drift is None else list(funnel.identity_drift)
        ),
        # T137. Its own section, and folded into no hash in `manifest`.
        "provenance": provenance_to_dict(funnel.provenance),
        # T185. Its own section: whether each ranker/review gate decided on the TENANT's data.
        # It restates no count above; `stages[].drops` still say what the gates did.
        "tenant_assumptions": tenant_assumptions_to_dict(funnel.tenant_assumptions),
        # D-683. Where direct and other leads left the slate, by tier. Its own section: it restates
        # no stage above, and each step's total is cross-checked against the stage counter.
        "direct_share": direct_share_to_dict(funnel.direct_share),
        "liveness": {
            # All None when the shortlist was not probed. `instrumented` is emitted so a reader
            # never has to infer "unmeasured" from a null, the same way each stage does.
            "instrumented": funnel.liveness.instrumented,
            "checked": funnel.liveness.checked,
            "dead": funnel.liveness.dead,
            "unknown": funnel.liveness.unknown,
            "alive": funnel.liveness.alive,
            # A subset of `unknown`; do not add it to the others when reconciling.
            "gone_after_redirect": funnel.liveness.gone_after_redirect,
            "struck": funnel.liveness.struck,
            "closed": funnel.liveness.closed,
            "strikes_cleared": funnel.liveness.strikes_cleared,
            # A subset of `alive`, and a count over the death probe's pages. Neither reconciles
            # against the others.
            "rejected_by_live_text": funnel.liveness.rejected_by_live_text,
            "swept_by_live_text": funnel.liveness.swept_by_live_text,
        },
        # D-325. Its own section, NOT more keys under `liveness`: different population, and this
        # one WRITES. Summing the two probe counts would be summing two questions.
        "death_probe": death_probe_to_dict(funnel.death_probe),
        # T96. Its own section, NOT keys under `liveness` or `death_probe`: a third population
        # (the leads this run DELIVERED, not the corpus and not the shortlist), a different
        # host, and it WRITES a per-version cache. None of its counts add to either neighbour's.
        "form_questions": form_questions_to_dict(funnel.form_questions),
        "resume_sweep": resume_sweep_to_dict(funnel.resume_sweep),
        # T42. Its own section: a different judge, over a different population (the whole
        # delivered slate, not the shortlist re-fetch), that also WRITES (a persisted
        # `final_gate:` row).
        "gate": gate_to_dict(funnel.gate),
        # T110. Its own section, and NOT more keys under `stages[].pdf`: a different population
        # (the leads that SURVIVE to the apply lane, not the leads that attempted a render) read
        # at a later moment (after the form sweep, not before the tailor loop). Folding it into
        # that stage would redefine a denominator every earlier funnel already published.
        # Distinct from `lanes` below, which is JD ACQUISITION — see `ApplyLaneCohort`.
        "apply_lane": apply_lane_to_dict(funnel.apply_lane),
        # Its own section, outside `stages` and every cross-check: a standing population, not
        # a drop, so it can sit in no reconciliation identity.
        "buried": buried_to_dict(funnel.buried),
        # T317. Its own section, outside `stages` and every cross-check: a size, not a count.
        "store_size": store_size_to_dict(funnel.store_size),
        "stub_rate": {
            "open_postings": funnel.stub_rate.open_postings,
            "stubs": funnel.stub_rate.stubs,
            # None, never 0.0, over an empty corpus — see StubRate.rate.
            "rate": funnel.stub_rate.rate,
        },
        "fabrication": {
            "lane": funnel.fabrication.lane,
            "bullets_seen": funnel.fabrication.bullets_seen,
            "kept": funnel.fabrication.kept,
            "unchanged": funnel.fabrication.unchanged,
            "judge_rejected": funnel.fabrication.judge_rejected,
            "overmatch_filtered": funnel.fabrication.overmatch_filtered,
            "budget": funnel.fabrication.budget,
            "error": funnel.fabrication.error,
            "no_candidate": funnel.fabrication.no_candidate,
            "lane_dead": funnel.fabrication.lane_dead,
            "provenance_rejected": funnel.fabrication.provenance_rejected,
            "lift_rejected": funnel.fabrication.lift_rejected,
            "banned_register_rejected": funnel.fabrication.banned_register_rejected,
            "buzzword_rejected": funnel.fabrication.buzzword_rejected,
            "verb_diversity_rejected": funnel.fabrication.verb_diversity_rejected,
            "requirement_echo_rejected": funnel.fabrication.requirement_echo_rejected,
            "filter_structural_rejected": funnel.fabrication.filter_structural_rejected,
            "other": funnel.fabrication.other,
            "rejected": funnel.fabrication.rejected,
        },
        "coverage": {
            "leads_measured": funnel.coverage.leads_measured,
            "leads_with_fraction": funnel.coverage.leads_with_fraction,
            # None, never 0.0, when no lead has a fraction — see CoverageSummary.
            "mean_fraction": funnel.coverage.mean_fraction,
            "median_fraction": funnel.coverage.median_fraction,
            "top_missing": [
                {"term": term, "count": count} for term, count in funnel.coverage.top_missing
            ],
        },
        "scan": {
            "ran": funnel.scan.ran,
            "boards_attempted": funnel.scan.boards_attempted,
            # The full five-way partition of `boards_attempted`, always present. A bucket that
            # is genuinely empty emits 0 — measured, and not the same claim as a missing key.
            "boards_complete": funnel.scan.boards_complete,
            "boards_partial": funnel.scan.boards_partial,
            "boards_unchanged": funnel.scan.boards_unchanged,
            "boards_failed": funnel.scan.boards_failed,
            "boards_head": funnel.scan.boards_head,
            "dead_boards": list(funnel.scan.dead_boards),
            "silent_boards": [
                {"board": board, "error": error} for board, error in funnel.scan.silent_boards
            ],
            # `None` on a `--no-scan` run: nothing was attempted, so there is no identity to
            # check, and 0 == 0 would report a pass the run never earned.
            "boards_reconciled": funnel.scan.boards_reconciled,
            "postings_seen": funnel.scan.postings_seen,
            # T39. A SUBSET of `boards_complete`, never summed into `boards_reconciled` — see
            # `ScanContext.empty_complete_guarded`. `[]` when the guard did not fire, which is
            # every healthy run; sorted so two runs naming the same boards render identically.
            "empty_complete_guarded": sorted(funnel.scan.empty_complete_guarded),
            # T74. Sorted for the same reason: two runs naming the same boards must render
            # identically. A non-empty list here always sits inside `boards_partial`.
            "throttle_retries": funnel.scan.throttle_retries,
            "throttle_exhausted": sorted(funnel.scan.throttle_exhausted),
            "boards_retried": funnel.scan.boards_retried,
            "boards_retried_better": funnel.scan.boards_retried_better,
            "boards_retry_not_asked": funnel.scan.boards_retry_not_asked,
            # T354e. `null` when not measured, on the `fetch_cost` rule — never a
            # zeroed block, which would claim a retry that never ran.
            # `requests_per_recovered` is `null` when nothing healed — an
            # undefined ratio is not 0. `open` is the store's own count after
            # the scan, counted apart from the tallied dispositions.
            "pending_details": None if funnel.scan.pending_details is None else {
                "healed": funnel.scan.pending_details.healed,
                "failed": funnel.scan.pending_details.failed,
                "deferred": funnel.scan.pending_details.deferred,
                "gone": funnel.scan.pending_details.gone,
                "expired": funnel.scan.pending_details.expired,
                "dropped": funnel.scan.pending_details.dropped,
                "retry_gets": funnel.scan.pending_details.retry_gets,
                "requests_per_recovered": (
                    None
                    if funnel.scan.pending_details.requests_per_recovered is None
                    else round(funnel.scan.pending_details.requests_per_recovered, 3)
                ),
                "open": funnel.scan.pending_details.open,
            },
            # T117. `null` when not measured, on the `fetch_cost` rule below — never `[]`,
            # which would claim the population was looked for and found empty. Already ordered
            # biggest-hole-first by the query; `provider` and `board_slug` are split for the
            # same reason `sources` splits them.
            "watched_never_complete": None if funnel.scan.watched_never_complete is None else [
                {
                    "provider": row.provider,
                    "board_slug": row.board_slug,
                    "open_postings": row.open_postings,
                }
                for row in funnel.scan.watched_never_complete
            ],
            # T126. `null` when not measured, on the rule above. Already ordered stalest-first
            # by the query. `band` is serialized beside `days_since_complete` so a consumer
            # reads the same closed catalog the markdown bands on rather than re-deriving one.
            "watched_stale_complete": None if funnel.scan.watched_stale_complete is None else [
                {
                    "provider": row.provider,
                    "board_slug": row.board_slug,
                    "open_postings": row.open_postings,
                    "days_since_complete": row.days_since_complete,
                    "band": row.band,
                }
                for row in funnel.scan.watched_stale_complete
            ],
            # Ordered most-expensive first so the constraint is the first row a reader sees.
            "fetch_cost": None if funnel.scan.fetch_cost is None else [
                {
                    "provider": row.provider,
                    "boards": row.boards,
                    "seconds": round(row.seconds, 3),
                    "untimed": row.untimed,
                    "mean_latency_seconds": (
                        None if row.mean_latency_seconds is None
                        else round(row.mean_latency_seconds, 3)
                    ),
                }
                for row in sorted(
                    funnel.scan.fetch_cost, key=lambda r: r.seconds, reverse=True
                )
            ],
            # T343. The longest chains first; `hosts` counts every host, so the cut shows.
            "host_cost": None if funnel.scan.host_cost is None else {
                "hosts": len(funnel.scan.host_cost),
                "rows": [
                    {
                        "host": row.host,
                        "requests": row.requests,
                        "attempts": row.attempts,
                        "span_seconds": round(row.span_seconds, 3),
                        "service_seconds": round(row.service_seconds, 3),
                        "pace_seconds": round(row.pace_seconds, 3),
                        "lock_wait_seconds": round(row.lock_wait_seconds, 3),
                        "in_flight": row.in_flight,
                        "first_request_seconds": None if row.first_request_seconds is None
                        else round(row.first_request_seconds, 1),
                    }
                    for row in _longest_chains(funnel.scan.host_cost)
                ],
            },
        },
        # Where the run's wall clock went. Ordered as the stages RAN, not by cost: the whole
        # point is that consecutive marks sum to the run, so an unaccounted block shows up as a
        # row rather than as a missing total.
        "stage_durations": None if funnel.stage_durations is None else [
            {"name": row.name, "seconds": round(row.seconds, 3)}
            for row in funnel.stage_durations
        ],
        # T361. Additive, like `stage_durations`: `artifact_version` stays 9, no existing key
        # moved. What collecting each funnel section cost.
        "section_timings": None if funnel.section_timings is None else [
            {"name": row.name, "seconds": round(row.seconds, 3)}
            for row in funnel.section_timings
        ],
        # Board DISCOVERY coverage (D-274), deliberately adjacent to `scan` because it is
        # the denominator `scan` never had. Not to be read as the `coverage` key above,
        # which is resume keyword coverage.
        "board_coverage": board_coverage_to_dict(funnel.board_coverage),
        # D7 — the JD-acquisition lanes (§4). Beside `scan` and `board_coverage` because all
        # three answer "how much did this run reach", and this is the only one of the three
        # that can reach a company no provider can. Always present, `[]` when no lane ran: a
        # missing key would read as an older artifact rather than as a run with lanes off.
        "lanes": [
            {
                "name": lane.name,
                # All twelve catalog keys, in catalog order, every time. A zero here is measured.
                "counts": dict(lane.counts),
                "attempted": lane.attempted,
                "resolved": lane.resolved,
                # attempted > 0 and resolved == 0 — a tier that tried and recovered nothing.
                # Not derivable as `resolved == 0`, which is also true of a lane with no work.
                "is_silent_outage": lane.is_silent_outage,
                # The per-run company cap, both sides, as `provider:slug`. `admitted` counts
                # the companies the cap APPROVED and the store did not already hold at that
                # moment — which is what says whether the cap bound the run, NOT reach added.
                "admitted": [f"{provider}:{slug}" for provider, slug in lane.admitted],
                "refused": [f"{provider}:{slug}" for provider, slug in lane.refused],
                # The reach actually added: the approved subset that became a company row.
                # Beside `admitted` rather than replacing it, because an approval whose bodies
                # were all unavailable is approved and never stored, and only this key sees it.
                "persisted_new": [f"{provider}:{slug}" for provider, slug in lane.persisted_new],
                # Pages actually fetched per search. Additive, like `lanes` itself was: `[]` for
                # a lane whose search does not paginate, so a reader can tell "no paging here"
                # from "one page each" without consulting the configuration that produced it.
                "search_pages": [
                    {"url": url, "pages": pages} for url, pages in lane.search_pages
                ],
                # How each of those searches ENDED, index for index with `search_pages` (T144).
                # A new key rather than a widened `search_pages`, so no reader of that key moves;
                # `[]` for a lane that makes no search or does not report it.
                "search_outcomes": [
                    {
                        "end": outcome.end,
                        "failure": outcome.failure,
                        "status_code": outcome.status_code,
                    }
                    for outcome in lane.search_outcomes
                ],
                # What asking a refused request once more brought (T552), or `null`.
                "second_try": None if lane.second_try is None else asdict(lane.second_try),
                # The undeclared tenant data nothing was requested for (T188), or `null`.
                "not_attemptable": lane.not_attemptable,
                # The parts of the search left out while the rest ran (T188b), or `[]`.
                "not_attempted": list(lane.not_attempted),
                # `counts.not_attemptable` by cause (T492), or `{}` for a lane that does not tell
                # them apart.
                "skipped": dict(lane.skipped),
                # The lane's cost, split at the fetch/apply boundary. `null` means NOT
                # MEASURED, never 0.0 — a lane that raised before it was timed reports
                # absence rather than a free lane.
                "fetch_seconds": lane.fetch_seconds,
                "apply_seconds": lane.apply_seconds,
                # The STAGE's own wall clock (SP2), same value on every lane this run --
                # `null` when the stage ran inline (`skip_scan=True`) rather than overlapped.
                "stage_elapsed_seconds": lane.stage_elapsed_seconds,
            }
            for lane in funnel.lanes
        ],
        "stages": [_stage_json(stage) for stage in funnel.stages],
        "cross_checks": [
            {
                "name": check.name,
                "in_memory": check.in_memory,
                "from_store": check.from_store,
                "agrees": check.agrees,
                "note": check.note,
            }
            for check in funnel.cross_checks
        ],
        "leads": [
            {
                "posting_id": lead.posting_id,
                "title": lead.title,
                "company": lead.company,
                "provider": lead.provider,
                "board_slug": lead.board_slug,
                "company_source": lead.company_source,
                "out_dir": lead.out_dir,
                "pdf_built": lead.pdf_built,
                # null, never []: a posting that names no place has not named an empty place
                # (D-323). Read `manifest.location_filter_mode` before reading `location_class`
                # — in `soft` mode the hard gate never ran.
                "locations": list(lead.locations) if lead.locations is not None else None,
                "location_class": lead.location_class(funnel.manifest.target_countries),
            }
            for lead in funnel.leads
        ],
        "sources": [
            {
                "provider": item.provider,
                "board_slug": item.board_slug,
                "company_source": item.company_source,
                "open_postings": item.open_postings,
                # null, never 0: both are dedup-attribution quantities and dedup is P6. 0 would
                # assert no source ever arrived second, which is the opposite of unknown.
                "unique": item.unique,
                "assisted": item.assisted,
                "eligible": item.eligible,
                "leads": item.leads,
                "applied": item.applied,
            }
            for item in funnel.sources
        ],
        "source_totals": [
            {
                "name": total.name,
                "funnel": total.funnel,
                "per_source": total.per_source,
                "agrees": total.agrees,
                "note": total.note,
            }
            for total in funnel.source_totals
        ],
        "unattributed_evaluations": funnel.unattributed_evaluations,
        "abstain": {
            "rules": [
                {
                    "rule_id": rule.rule_id,
                    "family": rule.family,
                    "observed": rule.observed,
                    "met": rule.met,
                    "unmet": rule.unmet,
                    "abstained": rule.unknown,
                    # None, never 0.0 — a rate over zero rows is undefined, and 0% would
                    # make a rule that has never fired the healthiest in the catalog.
                    "abstain_rate": rule.abstain_rate,
                    "never_fired": rule.never_fired,
                    "fully_abstaining": rule.fully_abstaining,
                    # Its family is field-tier and does not apply to this profile's
                    # career_field, so zero rows is correct scoping, not a dead rule. Without
                    # this key such a rule reads as never_fired=false / abstain_rate=null and
                    # is indistinguishable from noise.
                    "not_applicable": rule.not_applicable,
                }
                for rule in funnel.abstain.rules
            ],
            "rule_count": len(funnel.abstain.rules),
            "never_fired": len(funnel.abstain.never_fired),
            "not_applicable": len(funnel.abstain.not_applicable),
            "fully_abstaining": len(funnel.abstain.fully_abstaining),
            "out_of_catalog": list(funnel.abstain.out_of_catalog),
            "out_of_catalog_rows": funnel.abstain.out_of_catalog_rows,
            "unattributed_rows": funnel.abstain.unattributed,
            "total_rows": funnel.abstain.total_rows,
        },
    }


def _fmt(value: int | None) -> str:
    return "not instrumented" if value is None else str(value)


def _provider_rollup(sources: Sequence[SourceOutcome]) -> list[tuple[str, int, int, int, int, int]]:
    """(provider, boards, open, eligible, leads, applied), busiest first.

    Kept beside the per-board table rather than replacing it because the two answer different
    questions. PROGRAM.md's breadth argument — whether direct-ATS-only can carry the volume —
    is a question about PROVIDERS, and 118 board rows do not answer it at a glance.
    """
    totals: dict[str, list[int]] = {}
    for item in sources:
        row = totals.setdefault(item.provider, [0, 0, 0, 0, 0])
        row[0] += 1
        row[1] += item.open_postings
        row[2] += item.eligible
        row[3] += item.leads
        row[4] += item.applied
    return sorted(
        ((provider, *counts) for provider, counts in totals.items()),  # type: ignore[misc]
        key=lambda row: (-row[4], -row[3], -row[2], row[0]),
    )


def _lane_cost_line(lane: LaneReport) -> str:
    """One line splitting a lane's wall clock into paced fetching and serial applying.

    Spelled out rather than left to the reader to divide, because the RATIO is the diagnostic:
    a lane that is 95% fetch is throttled upstream and parallelising the lanes would help it,
    while one that is 95% apply is queued behind the single writer and parallelising would not.

    `NOT MEASURED` rather than `0.0s` when either half is absent. A lane that raised before it
    was timed has to be distinguishable from a lane that genuinely cost nothing — the same
    reason the twelve `AcquisitionOutcome` zeros are all printed.
    """
    if lane.fetch_seconds is None or lane.apply_seconds is None:
        return "Cost: **NOT MEASURED**"
    total = lane.fetch_seconds + lane.apply_seconds
    share = f"{100 * lane.fetch_seconds / total:.0f}% fetch" if total > 0 else "no measurable cost"
    line = (
        f"Cost: {total:.1f}s total — {lane.fetch_seconds:.1f}s paced fetching, "
        f"{lane.apply_seconds:.1f}s applying ({share})"
    )
    # The STAGE's own wall clock (SP2) -- absent when the stage ran inline (`skip_scan=True`)
    # rather than on the overlapped background thread, which already has its cost in
    # `stage_durations["lanes"]` and needs no second number here.
    if lane.stage_elapsed_seconds is not None:
        line += f" · lane stage ran {lane.stage_elapsed_seconds:.1f}s (background, overlapped)"
    return line


def _second_try_lines(second: SecondTry | None) -> list[str]:
    """The second try in one line, or nothing for a lane that has none or was refused nothing."""
    if second is None or not (second.ads_refused or second.searches_asked):
        return []
    return [
        f"Asked once more: {second.ads_got} of {second.ads_asked} ads answered "
        f"({second.ads_refused - second.ads_asked} left untried), "
        f"{second.searches_got} of {second.searches_asked} entry-level searches",
        "",
    ]


def _lane_section(lanes: Sequence[LaneReport]) -> list[str]:
    """The `## Lanes` section, or nothing at all when no lane ran.

    Every one of the twelve outcomes gets a row, including the zeros, because `AcquisitionTally`
    measured all twelve — a table that listed only the non-zero rows would make an outcome that
    was measured at 0 indistinguishable from one that is not instrumented. `SILENT OUTAGE` is
    spelled out rather than left as a bool, because it is the line a reader is meant to act on.
    """
    if not lanes:
        return []
    lines = ["", "## Lanes", ""]
    for lane in lanes:
        outage = (
            " — **SILENT OUTAGE: attempted work, recovered no body**"
            if lane.is_silent_outage
            else ""
        )
        lines += [
            f"### {lane.name}",
            "",
            f"{lane.attempted} attempted · {lane.resolved} resolved · "
            f"{len(lane.admitted)} new companies admitted · "
            f"{len(lane.persisted_new)} persisted · "
            f"{len(lane.refused)} refused by the cap{outage}",
            "",
            *(
                [
                    f"**not attemptable: `{lane.not_attemptable}`** — undeclared tenant data, "
                    "so nothing was requested for it.",
                    "",
                ]
                if lane.not_attemptable is not None
                else []
            ),
            *(
                [
                    "not attempted: "
                    + ", ".join(f"`{note}`" for note in lane.not_attempted)
                    + " — nothing was requested for these.",
                    "",
                ]
                if lane.not_attempted
                else []
            ),
            _lane_cost_line(lane),
            "",
            *_second_try_lines(lane.second_try),
            "| outcome | count |",
            "|---|---:|",
        ]
        lines += [f"| {name} | {count} |" for name, count in lane.counts.items()]
        lines += [
            "",
            "*Companies already in the store are admitted free and appear in no list below — "
            "`admitted` is what the cap APPROVED and the store did not already hold at approval "
            "time, not the companies the lane touched and not the reach this run added. "
            "Admission is decided before any body is fetched, so an approved company whose "
            "bodies were all unavailable is approved and never stored: `persisted` is the "
            "subset that became a company row, and it is the reach added.*",
            "",
            f"- **admitted:** {_lane_companies(lane.admitted)}",
            f"- **persisted:** {_lane_companies(lane.persisted_new)}",
            f"- **refused:** {_lane_companies(lane.refused)}",
        ]
        if lane.search_pages:
            # Rendered only when the lane paginates. A facet showing fewer pages than the rest
            # ran out of results; one showing the ceiling on every line is TRUNCATED, and that
            # is the reading a posting count alone cannot support.
            if lane.search_outcomes:
                # How each search ended sits beside its depth: a search cut short on page 2 and
                # one that ran out there show the same page count, and only this column differs.
                lines += [
                    "",
                    "| search | pages fetched | ended |",
                    "|---|---:|---|",
                ]
                lines += [
                    f"| {url} | {pages} | {_search_outcome_cell(outcome)} |"
                    for (url, pages), outcome in zip(
                        lane.search_pages, lane.search_outcomes, strict=True
                    )
                ]
            else:
                lines += [
                    "",
                    "| search | pages fetched |",
                    "|---|---:|",
                ]
                lines += [f"| {url} | {pages} |" for url, pages in lane.search_pages]
    return lines


def _search_outcome_cell(outcome: SearchOutcome) -> str:
    """`ended`, or the end with its typed cause: `later_page_failed (fetch_failure 403)`."""
    if outcome.failure is None:
        return outcome.end
    status = "" if outcome.status_code is None else f" {outcome.status_code}"
    return f"{outcome.end} ({outcome.failure}{status})"


def _lane_companies(keys: Sequence[tuple[str, str]]) -> str:
    """`provider:slug`, in the order the lane presented them, or an explicit `none`."""
    return ", ".join(f"`{provider}:{slug}`" for provider, slug in keys) or "none"


def funnel_to_markdown(funnel: RunFunnel) -> str:
    """The half a human reads. Gate P0 requires the artifact to answer, on its own, which
    source produced each lead and why every non-lead was dropped — so every drop is named
    and counted here, and the leads table carries its board."""
    verdict = "RECONCILES" if funnel.reconciles else "DOES NOT RECONCILE"
    lines = [
        f"# boardwatch run {funnel.run_id} — funnel",
        "",
        f"- **started:** {funnel.started_at.isoformat() if funnel.started_at else '—'}",
        f"- **finished:** {funnel.finished_at.isoformat() if funnel.finished_at else '—'}",
        f"- **reconciliation:** {verdict}",
    ]
    if funnel.fresh_hours is not None:
        lines.append(f"- **fresh delivery:** first seen within {funnel.fresh_hours} hours")
    if funnel.fatal:
        lines.append(f"- **FATAL:** {funnel.fatal}")
    m = funnel.manifest
    lines += [
        "",
        "## Manifest",
        "",
        "*What this run ran AS. Two runs sharing every hash below should turn the same corpus "
        "into the same leads. A hash tied to the profile is `—` on a run with no profile. "
        "`location filter mode` is not a hash — it is already inside `config hash`, and is "
        "repeated in plain text because it is what makes each lead's `location gate` verdict "
        "readable: in `soft` the hard location gate never ran. `target countries` is what "
        "that verdict was read against.*",
        "",
        *_identity_drift_lines(funnel.identity_drift),
        "| field | value |",
        "|---|---|",
        f"| status | {m.status} |",
        f"| code fingerprint | {m.code_fingerprint} |",
        f"| config hash | {m.config_hash} |",
        f"| profile facts hash | {m.profile_facts_hash or '—'} |",
        f"| profile row hash | {m.profile_row_hash or '—'} |",
        f"| rules hash | {m.rules_hash or '—'} |",
        f"| routing hash | {m.routing_hash or '—'} |",
        f"| location filter mode | {m.location_filter_mode} |",
        f"| target countries | "
        f"{'—' if m.target_countries is None else ', '.join(m.target_countries) or '(none)'} |",
        "",
        "*`config hash` covers the decision-relevant `Settings`; `profile row hash` covers the "
        "five profile columns the ranker reads (incl. `exclude_titles`) plus the two "
        "user-overridable catalogs that decide a drop bucket — `leveling.yaml` and "
        "`taxonomy.yaml`. Corpus membership is in neither: watching a board changes which "
        "postings exist without moving any hash here.*",
        "",
        # T111.
        "*`routing hash` is the one value above that is NOT about which postings became leads. "
        "It covers which LANE a delivered lead lands in — the knobs `config hash` "
        "excludes that can still move a lead between the apply queue and `_review`, plus the "
        "source of the six modules that decide the lane. Two runs whose five hashes agree and "
        "whose routing hash differs are not comparable as apply-lane volume readings. It is "
        "outside `policy_version`, so a routing change reopens no disposition.*",
        "",
        *_provenance_lines(funnel.provenance),
        "## Scan",
        "",
    ]
    if funnel.scan.ran:
        if funnel.scan.silent_boards:
            lines += [
                f"Boards that failed every scan for {SILENT_DAYS}+ days, the newest first:", ""
            ]
            lines += [f"- {board}: {error}" for board, error in funnel.scan.silent_boards]
            lines.append("")
        if funnel.scan.dead_boards:
            lines += ["Boards dead for 3+ pipeline scans:", ""]
            lines += [f"- {board}" for board in funnel.scan.dead_boards]
            lines.append("")
        lines.append(
            f"{funnel.scan.boards_attempted} boards attempted · "
            f"{funnel.scan.boards_complete} complete · {funnel.scan.boards_partial} partial · "
            f"{funnel.scan.boards_unchanged} unchanged · {funnel.scan.boards_failed} failed · "
            # T340: named only once a head scan ran, so a run without one reads as before
            f"{f'{funnel.scan.boards_head} head · ' if funnel.scan.boards_head else ''}"
            f"{funnel.scan.postings_seen} postings listed"
        )
        lines.append("")
        outcomes = "five" if funnel.scan.boards_head else "four"
        if funnel.scan.boards_reconciled:
            lines.append(
                f"*The {outcomes} outcomes partition the boards attempted, and here they sum to "
                "it. `partial` is a board a detail budget truncated; `unchanged` is a board that "
                "returned 304 — neither is a failure, and neither is a board that did nothing.*"
            )
        else:
            lines.append(
                f"**NO — the {outcomes} outcomes do not sum to the boards attempted; some board is "
                "unaccounted for.**"
            )
        lines.append("")
        lines.append(
            "*Throughput, not a funnel edge: an unchanged board lists nothing, so this is a "
            "different population from the corpus below.*"
        )
        if funnel.scan.empty_complete_guarded:
            # The operator follows the run log's link to THIS file, so the JSON key alone would
            # leave the guard invisible on the surface the log actually points at. Named, not
            # counted, for the same reason the JSON and the run log name them.
            lines.append(
                f"**{len(funnel.scan.empty_complete_guarded)} board(s) answered `complete` with "
                "ZERO postings while still holding open ones, and were treated as `unchanged` "
                "rather than closed: "
                f"{', '.join(sorted(funnel.scan.empty_complete_guarded))}.** *Counted inside "
                "`complete` above — the guard refuses the closure, not the scan.*"
            )
            lines.append("")
        if funnel.scan.throttle_retries or funnel.scan.throttle_exhausted:
            # Reported even when nothing was abandoned: a run that spent retries and lost no
            # rows is the throttle WORKING, and a reader who only ever sees this line when it
            # failed cannot tell a healthy service from one that is degrading.
            lines.append(
                f"**{funnel.scan.throttle_retries} request(s) were retried against a provider "
                "throttle.** "
                + (
                    f"*{len(funnel.scan.throttle_exhausted)} board(s) still lost rows to it and "
                    "are counted `partial` or `failed` above, so nothing they failed to list was "
                    "closed: "
                    f"{', '.join(sorted(funnel.scan.throttle_exhausted))}.*"
                    if funnel.scan.throttle_exhausted
                    else "*Every one of them cleared; no board lost rows.*"
                )
            )
            lines.append("")
        if funnel.scan.boards_retried or funnel.scan.boards_retry_not_asked:
            lines.append(
                f"**{funnel.scan.boards_retried} refused board(s) were asked again**, "
                f"{funnel.scan.boards_retried_better} came back better; "
                f"{funnel.scan.boards_retry_not_asked} were not asked again."
            )
            lines.append("")
        if funnel.scan.pending_details is not None:
            # T354e. Reported whenever a scan ran, on the same rule as the JSON
            # block: a night with no pending work says so, which is a different
            # statement from a night whose retry never ran. The ratio is left
            # unwritten when nothing healed — 0 would read as "recovered for
            # free" on a night that recovered nothing.
            pending = funnel.scan.pending_details
            ratio = (
                "" if pending.requests_per_recovered is None
                else f" ({pending.requests_per_recovered:.1f} request(s) per recovered JD)"
            )
            lines.append(
                f"**{pending.healed} pending detail(s) healed"
                + (
                    f" on {pending.retry_gets} retry request(s){ratio}"
                    if pending.retry_gets
                    else ""
                )
                + f"; {pending.failed} failed, {pending.deferred} deferred, {pending.gone} gone, "
                f"{pending.expired} expired, {pending.dropped} dropped; "
                f"{pending.open} pending record(s) open.**"
            )
            lines.append("")
        lines.extend(_watched_never_complete_markdown(funnel.scan.watched_never_complete))
        lines.extend(_watched_stale_complete_markdown(funnel.scan.watched_stale_complete))
        lines.extend(_fetch_cost_markdown(funnel.scan.fetch_cost))
        lines.extend(_host_cost_markdown(funnel.scan.host_cost))
    else:
        lines.append("skipped (`--no-scan`) — the corpus below is whatever was already stored.")

    # Run-level, so it sits OUTSIDE the `scan.ran` branch above: a `--no-scan` run still has
    # stages and still has a wall clock to account for. Placed immediately after the scan
    # because the scan is normally most of it, and the reader who has just been told what the
    # scan cost is the reader who needs to know what the other 40% was.
    lines += ["", "## Wall clock", ""]
    lines += _stage_durations_markdown(funnel.stage_durations)[1:]
    lines += _section_timings_markdown(funnel.section_timings)

    # The denominator the section above never had: how much of each board we can actually
    # see. Rendered here rather than at the end because a reader who has just been told
    # 14,238 postings were listed needs "out of how many" in the same breath.
    lines += ["", "## Board coverage", ""]
    lines += board_coverage_headline(funnel.board_coverage)
    lines += board_coverage_table(funnel.board_coverage)

    # Rendered only when a lane ran. The JSON half always carries `lanes` (as `[]`), which is
    # what a machine reader needs to tell "lanes off" from "older artifact"; a human reading a
    # run with every lane off is better served by the section being absent than by a heading
    # over a sentence saying nothing happened.
    lines += _lane_section(funnel.lanes)

    lines += [
        "",
        "## Funnel",
        "",
        "| stage | entered | advanced | dropped | reconciled |",
        "|---|---:|---:|---:|---|",
    ]
    for stage in funnel.stages:
        if stage.reconciled is None:
            mark = "—"
        elif stage.reconciled:
            mark = "yes (derived)" if stage.derived else "**yes**"
        else:
            mark = "**NO**"
        lines.append(
            f"| {stage.name} | {_fmt(stage.entered)} | {_fmt(stage.advanced)} | "
            f"{stage.dropped if stage.instrumented else '—'} | {mark} |"
        )

    falsifiable = [s.name for s in funnel.instrumented_stages if not s.derived]
    lines += [
        "",
        "`yes (derived)` means the stage balances by construction — its buckets are a "
        "partition of what entered, or one bucket is the remainder of the others — so it "
        "cannot fail. That is bookkeeping, not evidence; the numbers in such a stage are "
        "still the point, but the tick beside them proves nothing.",
        "",
        f"**Stages whose balance could actually have failed: {', '.join(falsifiable) or 'none'}.** "
        "Everything else that can catch a wrong number is in the cross-checks below.",
        "",
        "## Why every non-lead was dropped",
        "",
    ]
    for stage in funnel.stages:
        if not stage.instrumented:
            # Guarded rather than relying on every uninstrumented stage carrying a note: an
            # empty one rendered a bare `**` under "why every non-lead was dropped".
            lines += [f"### {stage.name}", ""]
            lines += [f"*{stage.note}*", ""] if stage.note else ["not measured this run.", ""]
            continue
        lines.append(f"### {stage.name} — {stage.entered} in, {stage.advanced} out")
        lines.append("")
        if stage.note:
            lines += [f"*{stage.note}*", ""]
        if not stage.drops:
            lines += ["nothing dropped here.", ""]
            continue
        for drop in stage.drops:
            suffix = f" — {drop.note}" if drop.note else ""
            lines.append(f"- **{drop.reason}**: {drop.count}{suffix}")
        if stage.dedup_detail:
            # Rendered UNDER a heading that says what they are not, because the bullets above
            # look identical and a reader skimming would otherwise sum the two lists.
            lines += ["", "Beside the drop — **not** dropped, and never summed into it:"]
            for key, value in stage.dedup_detail.items():
                lines.append(f"- `{key}`: {value}")
        lines.append("")

    lines += ["## Cross-checks", "", "| quantity | pipeline said | store says | agree |",
              "|---|---:|---:|---|"]
    for check in funnel.cross_checks:
        lines.append(
            f"| {check.name} | {check.in_memory} | {check.from_store} | "
            f"{'yes' if check.agrees else '**NO**'} |"
        )
    lines += [
        "",
        *[f"- *{check.name}*: {check.note}" for check in funnel.cross_checks if check.note],
        "",
        "## Leads",
        "",
    ]
    if funnel.leads:
        lines += [
            # D-268's rule, applied where the claim is made: a ratio records its MATCH RULE and
            # its CORPUS SIZE beside it, or only the numerator is quotable later. "no lead is
            # non-US" is worth nothing without both, and the retracted metric this replaces was
            # a grep that returned the same number whether the French city was there or not.
            f"*`location` is what the posting itself named — `—` where it named nothing, which "
            f"is not the same as naming an empty place. `location gate` is "
            f"`rank/location_gate.location_target(target countries).classify` over exactly "
            f"those strings, against the manifest's target countries above, evaluated over all "
            f"{len(funnel.leads)} lead(s) in this table. It is a positive allowlist, so it drops "
            f"only a CONFIRMED `out_of_target` and keeps `in_target` and `unknown`; `abstain` "
            f"means it could not decide (no targets, or a target with no country pack) — and it "
            f"only ran at all if the manifest's location filter mode above reads `hard`.*",
            "",
            "| posting | title | company | location | location gate | source board "
            "| registry/user "
            "| PDF | folder |",
            "|---:|---|---|---|---|---|---|---|---|",
        ]
        for lead in funnel.leads:
            lines.append(
                f"| {lead.posting_id} | {lead.title} | {lead.company} | "
                f"{'; '.join(lead.locations) if lead.locations else '—'} | "
                f"{lead.location_class(m.target_countries)} | "
                f"{lead.provider}:{lead.board_slug} | {lead.company_source} | "
                f"{'yes' if lead.pdf_built else '**no**'} | {lead.out_dir} |"
            )
    else:
        lines.append("none.")

    lines += [
        "",
        "## Per-source outcomes",
        "",
        f"{len(funnel.sources)} boards owning an open posting, or a lead from this run.",
        "",
        # P6: dedup attribution is its own phase.
        "`unique` and `assisted` are **not instrumented** — both attribute a duplicate posting "
        "to the sources that carried it (`assisted` credits a source that arrived second for a "
        "posting another source won), and this report does not measure that. They are not 0: "
        "reporting 0 would assert that no source ever arrived second.",
        "",
        "`open` is every OPEN posting the board owns, **not** what it listed this run — an "
        "unchanged board lists nothing and would otherwise show a denominator of zero.",
        "",
        "| board | registry/user | open | unique | assisted | eligible | leads | applied |",
        "|---|---|---:|---|---|---:|---:|---:|",
    ]
    for item in funnel.sources:
        lines.append(
            f"| {item.board} | {item.company_source} | {item.open_postings} | "
            f"{_fmt(item.unique)} | {_fmt(item.assisted)} | {item.eligible} | "
            f"{item.leads} | {item.applied} |"
        )
    if not funnel.sources:
        lines.append("| _(none)_ | — | 0 | not instrumented | not instrumented | 0 | 0 | 0 |")

    lines += [
        "",
        "### By provider",
        "",
        "| provider | boards | open | eligible | leads | applied |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for provider, boards, open_postings, eligible_count, leads_count, applied_count in (
        _provider_rollup(funnel.sources)
    ):
        lines.append(
            f"| {provider} | {boards} | {open_postings} | {eligible_count} | "
            f"{leads_count} | {applied_count} |"
        )

    lines += [
        "",
        "### Attributable to a board",
        "",
        "| total | funnel | per-source | agree |",
        "|---|---:|---:|---|",
    ]
    for total in funnel.source_totals:
        lines.append(
            f"| {total.name} | {total.funnel} | {total.per_source} | "
            f"{'yes' if total.agrees else '**NO**'} |"
        )
    lines += [
        "",
        # D-028: `eligible` was deleted from the reconciliation for always agreeing.
        "*Both numbers are read from the store; what differs is the SHAPE of the count — a row "
        "count of this run's artifacts against a distinct-posting count resolved through "
        "`posting_versions`. Neither way it can disagree is reachable through today's tailor "
        "path, so read this as a guard against a future writer rather than as live evidence. "
        "Two quantities are deliberately NOT reconciled here. `eligible` cannot be: the "
        "per-board sweep groups the same subquery the verdict stage counts, by a NOT NULL "
        "foreign key, so it would agree for every possible database state. `applied` "
        "cannot be either: it counts distinct jobs per board, and summing per-board distinct "
        "counts is not the global distinct count if a job ever spans two boards.*",
        *[f"- *{total.name}*: {total.note}" for total in funnel.source_totals if total.note],
    ]

    never_fired = funnel.abstain.never_fired
    fully = funnel.abstain.fully_abstaining
    not_applicable = funnel.abstain.not_applicable
    lines += [
        "",
        "## Per-rule abstain",
        "",
        # `not applicable` is counted here because it is in NEITHER of the other two buckets:
        # without it the census stops partitioning the catalog and the missing rules read as
        # an arithmetic error.
        f"{len(funnel.abstain.rules)} rules in the catalog · {len(never_fired)} never fired · "
        f"{len(not_applicable)} not applicable to this field · "
        f"{len(fully)} fire but never decide · {funnel.abstain.total_rows} requirement rows",
        "",
        "A rule that has never fired reports `never fired`, **not 0%** — a rate over zero rows "
        "is undefined, and 0% would rank it as the healthiest rule in the catalog.",
        "",
        "| rule | family | observed | met | unmet | abstained | rate |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for rule in funnel.abstain.rules:
        # FIRST, exactly as `eligibility abstain` orders it: a not-applicable rule has zero
        # rows, so every later branch either mislabels it or formats a None rate and raises.
        # Zero rows is not enforced, it is entailed by the report's scope: `evaluate` drops
        # skip families before detection, the counts are scoped to an identity whose hash
        # covers career_field, and LLM-lane rows carry rule_id=None. Widen that scope (a
        # run-scoped or historical abstain report) and a rule could be both not-applicable
        # and non-empty, landing in two census buckets and printing over a real rate.
        if rule.not_applicable:
            rate = "not applicable"
        elif rule.never_fired:
            rate = "never fired"
        elif rule.fully_abstaining:
            rate = "**100%**"
        else:
            # 1051/1052 rounds to "100%" and would then read identically to a rule that
            # never decides at all, collapsing the two states this report keeps apart.
            rounded = f"{rule.abstain_rate:.0%}"
            rate = ">99%" if rounded == "100%" else rounded
        lines.append(
            f"| {rule.rule_id} | {rule.family} | {rule.observed} | {rule.met} | "
            f"{rule.unmet} | {rule.unknown} | {rate} |"
        )

    if funnel.abstain.out_of_catalog:
        lines += [
            "",
            f"**FAILURE — closed catalog violated:** {funnel.abstain.out_of_catalog_rows} rows "
            f"carry rule_ids the catalog does not declare: "
            f"{', '.join(funnel.abstain.out_of_catalog)}",
        ]

    live = funnel.liveness
    probe = funnel.death_probe
    forms = funnel.form_questions
    released = funnel.resume_sweep
    stub = funnel.stub_rate
    stub_rate = "not instrumented (empty corpus)" if stub.rate is None else f"{stub.rate:.2%}"
    fab = funnel.fabrication
    lines += [
        "",
        "## Liveness",
        "",
        (
            "not instrumented — the shortlist was not re-fetched this run, which is NOT the "
            "same as no dead postings"
            if not live.instrumented
            else f"{live.checked} leads re-fetched · {live.dead} withheld as gone · "
            f"{live.unknown} unknown (served), of which "
            f"{live.gone_after_redirect if live.gone_after_redirect is not None else '—'} "
            "were gone-after-redirect"
        ),
        f"- strikes: {'—' if live.struck is None else live.struck} struck, "
        f"{'—' if live.closed is None else live.closed} closed, "
        f"{'—' if live.strikes_cleared is None else live.strikes_cleared} cleared",
        "",
        # D-665: the strike counts.
        "*Liveness is never cached. A `dead` result withholds the lead from this run; on an "
        "unwatched posting it also counts as a strike, and two strikes a TTL apart close it. "
        "Only an explicit "
        "404/410 withholds, and only from the URL asked about; every other outcome — timeout, "
        "403, 5xx, no URL, and a 404 reached through a redirect — is served, because missing a "
        "real job costs more than one wasted résumé. A gone-after-redirect count that climbs "
        "while `withheld as gone` stays at 0 means the detector has been disarmed, not that the "
        "corpus is healthy.*",
        "",
        "## Death probe",
        "",
        (
            "not instrumented — the unreachable-by-the-scanner class was not swept this run, "
            "which is NOT the same as nothing having died"
            if probe is None
            else f"{probe.attempted} of {probe.due} due probed "
            f"({probe.budget_refused} refused by the budget, "
            f"{0 if probe.beside_scan is None else probe.beside_scan.left_due} LinkedIn jobs no "
            f"lead holds left due, {probe.unprobeable} have no URL) "
            f"· {probe.gone} answered gone · {probe.unknown} unknown · {probe.alive} alive "
            f"· {probe.closed} closed · {probe.strikes_cleared} strike counters cleared"
        ),
        "",
        (
            ""
            if probe is None
            else f"listings: {probe.companies_attempted} of {probe.companies_due} due "
            f"companies asked ({probe.companies_refused} refused by the company budget) "
            f"· {probe.listing_absent} rows absent · {probe.listing_present} present "
            f"· {probe.listing_unknown} unknown · {probe.closed_by_url} closed by URL "
            f"· {probe.closed_by_listing} closed by listing"
        ),
        "",
        # T334 / D-705: the empty-complete guard drain.
        (
            ""
            if probe is None or not probe.guard_boards
            else f"guard drain: {probe.guard_boards} watched board(s) past the drain "
            "threshold of consecutive nights refused by the empty-complete guard · "
            f"{probe.guard_rows} open rows handed to the URL probe "
            f"({probe.guard_attempted} asked this run, "
            f"{probe.guard_closed} closed) · {probe.guard_rows_unjudgeable} rows on Ashby or "
            "Greenhouse stay open, because their dead URL answers alive"
        ),
        *_death_probe_cost_markdown(probe),
        "",
        # D-314: lane postings can never close by absence. D-647: the Workday CXS probe.
        "*The only mechanism that can close a posting whose company is `watched = 0` — a lane "
        "re-acquires by SEARCH, so absence is never evidence for these rows and the board "
        "scanner never revisits them. Only a non-redirect 404/410 from the posting's "
        "own URL counts, and only twice in different runs, mirroring `CLOSE_AFTER_MISSES`. "
        "Sensitivity is LOW and measured: 4 of 60 postings the scanner had PROVED closed "
        "(6.7%, Wilson 95% CI 2.6%–15.9%), because a closed Workday requisition's page still "
        "answers 200 (0 of 37). It returned 0 false deaths against 90 live postings. `closed` "
        "staying at 0 is the expected reading, not evidence the class is healthy. A "
        "Workday row is asked through its CXS endpoint instead, where an unposted requisition "
        "answers 403 `S22`: 80 of 80 scanner-proven-closed Workday postings detected, 0 false "
        "deaths in 76 open.*",
        "",
        # T89.
        "*`ashby`, `greenhouse` and `lever` rows have a second, disjoint mechanism: "
        "membership of their company's ATS list endpoint, one GET per COMPANY. On those two "
        "hosts the URL probe was worse than blind — a dead Ashby posting answers 200 with an "
        "empty shell and a dead Greenhouse posting redirects to a 200, so the probe took its "
        "`alive` branch and ZEROED the strikes the row had earned. Measured live over 60 "
        "unwatched companies holding 246 open rows: 59 answered 200, none answered empty, and "
        "31 rows (12.6%) were absent from their own board. A non-200, an unparseable body, or "
        "an empty listing for a company that still holds open rows is `listing_unknown` and "
        "moves no counter — so `listing_unknown` climbing while `listing_absent` sits at 0 is "
        "the signature of this half being disarmed.*",
        "",
        # T334 / D-705.
        "*There is one exception to `watched = 0`: a WATCHED board the empty-complete "
        "guard refused on every pipeline night of the drain window has no miss counting either, "
        "so its open postings join the URL path and close only on their own two strikes. The "
        "board stays watched and a relist resumes ordinary miss counting. `guard_*` are part of "
        "the URL numbers above, not additions to them; Ashby and Greenhouse rows are counted as "
        "unjudgeable and left open, since their dead URL answers 200.*",
        "",
        "## Application forms",
        "",
        (
            "not instrumented — no delivered lead's Greenhouse form was asked for this run "
            "(no fetcher, or the budget is 0), which is NOT the same as no lead carrying a "
            "form-only hard stop"
            if forms is None
            else f"{forms.candidates} greenhouse leads delivered · {forms.cached} already "
            f"cached · {forms.fetched} fetched · {forms.unfetched} unfetched · "
            f"{forms.budget_refused} refused by the budget"
        ),
        "",
        # T91. The measurement is from 2026-09-17.
        "*A Greenhouse application form can carry hard stops the job description does not. "
        "Three apply-lane leads withdrawn after a hand check each carried a citizenship or "
        "export-control requirement that appeared ONLY on the form — a text search of the "
        "description (`body_text`) for citizen/clearance/ITAR/export found nothing on all "
        "three, so no rule, judge or ranker can see the class: they all read the frozen "
        "description. GREENHOUSE-ONLY by construction, not as a gap to close — Ashby and Lever "
        "do not publish the form at all — and reach was 22 of 400 apply-lane leads. A hit "
        "routes the lead to `_review` and NEVER produces a verdict, because an ineligible "
        "verdict has to quote the frozen description and the form is not that. `unfetched` "
        "climbing while `fetched` sits at 0 is the signature of the endpoint being unreachable "
        "(every fetch fails open, so the leads still shipped unheld); `budget_refused` above 0 "
        "is the knob `form_question_fetch_budget`, not a provider fault. `candidates` counts "
        "the leads this run DELIVERED, so it is a different population from `liveness` (the "
        "shortlist) and from the death probe (the unwatched corpus) and adds to neither.*",
        "",
        "## Released leads",
        "",
        (
            "not instrumented — the résumés of leads released from review were not swept this run"
            if released is None
            else f"{released.due} without a résumé · {released.rendered} rendered "
            f"({released.degraded} untailored) · {released.failed} failed · "
            f"{released.over_cap} left for a later run · "
            f"{released.pdf_missing_other} missing a PDF for another reason"
        ),
        "",
        "## Gate",
        "",
        *_gate_lines(funnel.gate),
        "",
        # T42 (D-477's "lever"); fails open per D-074; `beyond_slate` is T63.
        "*The final eligibility gate: a headless judge over the whole delivered slate, reading "
        "only the job description and the facts (never a prior engine verdict), routed through "
        "the same handshake `eligibility gate request`/`apply` uses. Never re-judges a lead "
        "with a current gate row. Fails OPEN at every step — a missing binary, a "
        "non-zero exit, a timeout, unparseable JSON, or a wrong item count all leave that "
        "batch's leads unjudged, never dropped, and `failed_open_batches` climbing with "
        "`judged` at 0 is the signature of the judge being entirely unreachable. "
        "`beyond_slate` counts the leads the judge saw but the run did not deliver: with "
        "`gate.depth` above `--top` the judge sees a deeper slate than the run tailors, and "
        "those leads were cut before the lane split — judged, never presented, never recorded "
        "`seen`, so they rank again next run carrying the verdict this run bought for them. "
        "They are counted in the shortlist stage's `capped_by_top_n`, which is what they were "
        "for delivery.*",
        "",
        # T107.
        "*On the second and third lines: `sent` is the only honest denominator for answer "
        "coverage — a `cached` lead was never asked about, so measuring against `candidates` "
        "would report a well-behaved all-cache run as a total outage. `missing_items` counts "
        "sent labels NO answer named (a lead can be lost this way with "
        "`failed_open_batches` at 0 and no alert); `refused_items` counts items that "
        "WERE answered and whose verdict `accept_oracle_verdict` then refused — a different "
        "fault needing a different fix. `seniority_fit` is split three ways because the parser "
        "folds an absent or out-of-catalog answer to `unclear`, which is also what a judge "
        "that genuinely could not tell returns: 215 of 1,999 stored verdicts are a REAL "
        "explicit `unclear` and counting those as malformed would report a seventh of the "
        "corpus as a parse failure.*",
        *_apply_lane_lines(funnel.apply_lane),
        *_buried_lines(funnel.buried),
        *direct_share_lines(funnel.direct_share),
        *_store_size_lines(funnel.store_size),
        "",
        "## Stub rate",
        "",
        f"{stub.stubs} of {stub.open_postings} open postings have an empty JD body · "
        f"rate {stub_rate}",
        "",
        "*A stub is a posting whose body the fetcher could not populate. boardwatch reads "
        "structured ATS JSON, so this should stay near zero; a non-trivial value is the signal "
        "that a scraped source has appeared and the recovery chain is now worth building.*",
        "",
        "## Fabrication gate",
        "",
        f"lane `{fab.lane}` · {fab.bullets_seen} bullets seen · {fab.rejected} rejected by a "
        f"truth gate ({fab.judge_rejected} judge, {fab.overmatch_filtered} overmatch) · "
        f"{fab.kept} kept · {fab.unchanged} unchanged",
        "",
        f"fallbacks: {fab.budget} budget · {fab.error} error · {fab.no_candidate} no_candidate "
        f"· {fab.lane_dead} lane_dead (the credential was dead; no call was made)",
        "",
        f"{fab.provenance_rejected} rewrites reverted to Tier-A for lack of provenance "
        "(a conservative veto, not a caught fabrication — excluded from `rejected` above)",
        "",
        f"{fab.lift_rejected} rewrites reverted to Tier-A for a verbatim JD-span lift or "
        "unusual capitalization copied from the JD (a conservative veto, not a caught "
        "fabrication — excluded from `rejected` above)",
        "",
        f"{fab.banned_register_rejected} rewrites reverted to Tier-A for a banned-register "
        f"cliché · {fab.buzzword_rejected} for exceeding the per-bullet buzzword-density "
        f"ceiling · {fab.verb_diversity_rejected} for repeating an opening verb past the "
        "résumé-wide cap (craft/register vetoes, not caught fabrications — excluded from "
        "`rejected` above)",
        "",
        f"{fab.requirement_echo_rejected} rewrites reverted to Tier-A for restating a JD "
        "qualification instead of describing real work (a craft/register veto, not a "
        "caught fabrication — excluded from `rejected` above)",
        "",
        f"{fab.filter_structural_rejected} rewrites reverted to Tier-A for a structural "
        "malformation (empty, multi-line, or too-long candidate) caught by the pre-judge "
        "overmatch filter (a structural reject, not a caught fabrication — excluded from "
        "`rejected` above)",
        "",
        # The target is bar metric B4.
        "*The target is 0 fabrications over n≥100. `bullets_seen` is n; the two truth gates "
        "are the fail-closed entailment judge and the deterministic overmatch filter. Tier A is "
        "structural and cannot fabricate, so it is not counted here. 0 bullets means the LLM "
        "lane did not run this run — an honest zero.*",
    ]
    if fab.other:
        lines += [
            "",
            f"**FAILURE — {fab.other} rewrite rows carried a drop_reason the closed catalog does "
            "not name.** A Tier-B outcome reached the funnel unclassified; this is a defect, not "
            "a new bucket.",
        ]

    cov = funnel.coverage
    mean = "—" if cov.mean_fraction is None else f"{cov.mean_fraction:.0%}"
    median = "—" if cov.median_fraction is None else f"{cov.median_fraction:.0%}"
    lines += [
        "",
        "## Keyword coverage",
        "",
        f"{cov.leads_measured} lead(s) measured · {cov.leads_with_fraction} with a JD naming "
        f"recognized requirement terms · mean coverage {mean} · median {median}",
        "",
        "*Of the requirement terms a JD asks for, how many the MASTER résumé genuinely has — a "
        "REPORT, never a veto: it changes no kept/dropped/degraded decision. The numerator is "
        "the authored résumé's real skills, never the tailored output, so a term a tailored "
        "bullet merely echoes still reads as missing. Mean/median are `—`, not 0%, when no lead "
        "had a JD with recognized requirements.*",
        "",
    ]
    if cov.top_missing:
        lines.append("Most-frequently missing requirement terms:")
        lines.append("")
        lines += [f"- **{term}**: missing from {count} lead(s)" for term, count in cov.top_missing]
    else:
        lines.append("No requirement terms were missing across the measured leads.")

    lines += [
        "",
        "## Unattributed",
        "",
        f"{funnel.unattributed_evaluations} evaluations in the whole store carry no run_id.",
        "",
        # D-019.
        "That means exactly one thing — the row predates run attribution — and the "
        "number can only shrink. **If it grew since the last run, a NULL leaked back in.** It "
        "is never folded into this run's counts and never reported as 0.",
    ]

    if funnel.board_moves:
        lines += ["", "## Board moves", ""] + [f"- {move}" for move in funnel.board_moves]
    if funnel.errors:
        lines += ["", "## Errors", ""] + [f"- {err}" for err in funnel.errors]

    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class WrittenArtifact:
    json_path: Path
    markdown_path: Path


def write_run_funnel(funnel: RunFunnel, out_dir: Path) -> WrittenArtifact:
    """Write both halves under `out_dir`, named by run so two runs a day cannot collide.

    Written OUTSIDE the git tree, as tailored résumés already are: generalization rule R7
    requires a sha256-pinned SHIPPED_DATA entry for any tracked `.json`, which a per-run
    artifact can never satisfy.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"funnel-{funnel.run_id}.json"
    markdown_path = out_dir / f"funnel-{funnel.run_id}.md"
    json_path.write_text(json.dumps(funnel_to_dict(funnel), indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(funnel_to_markdown(funnel), encoding="utf-8")
    return WrittenArtifact(json_path=json_path, markdown_path=markdown_path)


# Re-exported so callers assembling a funnel need one import, not four.
__all__ = [
    "ARTIFACT_VERSION",
    "ApplyLaneCohort",
    "BoardCoverageReport",
    "CodeProvenance",
    "CoverageSummary",
    "CrossCheck",
    "DeathProbeReport",
    "Drop",
    "ExecutionProvenance",
    "FabricationCounters",
    "GateCounters",
    "Lead",
    "LivenessCheck",
    "ProjectionCounters",
    "RunFunnel",
    "RunIdentity",
    "RunManifest",
    "ScanContext",
    "ShortlistCounts",
    "SourceTotal",
    "Stage",
    "StoreSize",
    "StubRate",
    "WrittenArtifact",
    "apply_lane_to_dict",
    "buried_to_dict",
    "build_coverage_summary",
    "build_fabrication_counters",
    "build_projection_counters",
    "build_run_funnel",
    "death_probe_to_dict",
    "form_questions_to_dict",
    "resume_sweep_to_dict",
    "funnel_to_dict",
    "funnel_to_markdown",
    "gate_to_dict",
    "identity_drift",
    "provenance_to_dict",
    "store_size_to_dict",
    "write_run_funnel",
]
