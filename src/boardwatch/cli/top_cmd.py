"""boardwatch top (§2.3): ranked shortlist computed on demand (D17).

The # column is the posting's DB id — `show <id>` takes exactly what top
displays (plan deviation 11). --new narrows the shortlist to postings with a
`new` event past the digest cursor (D18). rank_open_postings() is the
in-process top path the perf smoke benchmarks (§6.3-7).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import cast

import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy import ColumnElement, Connection, Engine, select

from boardwatch.cli._hints import print_next_step
from boardwatch.cli._profile_row import refuse_unusable_profile_row
from boardwatch.cli.context import build_context
from boardwatch.core.clock import utcnow
from boardwatch.core.dedup import Suppression, resolve_duplicates
from boardwatch.core.identity_kinds import IDENTITY_ALGORITHM_VERSION
from boardwatch.core.ledger import LedgerRow
from boardwatch.core.posting_identity import normalized_locations
from boardwatch.core.settings import Settings
from boardwatch.delivery.apply_routes import ApplyRoutes, load_apply_routes
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import ENGINE_KIND, engine_version
from boardwatch.eligibility.facts import Facts, ProfileRowInvalid
from boardwatch.eligibility.final_gate import gate_effort_key
from boardwatch.eligibility.preflight import engine_facts, run_eligibility
from boardwatch.eligibility.read import (
    current_gate_verdicts,
    current_level_readings,
    current_verdicts,
)
from boardwatch.extract.preflight import run_preflight
from boardwatch.extract.taxonomy import load_taxonomy
from boardwatch.lanes.dereference import posting_requisition_key
from boardwatch.pipeline.progress import StageProgress
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.direct_share import DirectShareTally
from boardwatch.rank.explain import why_summary
from boardwatch.rank.heuristic import (
    HardFilterClause,
    Score,
    generic_title_tokens_for,
    hard_filter_verdict,
    passes_hard_filters,
    profile_view_from_row,
    score_posting,
)
from boardwatch.rank.leveling import (
    FieldTier,
    entry_first_tier,
    field_tier,
    load_leveling,
    rank_tier,
    resolve_schemes,
)
from boardwatch.rank.location_gate import LocationTarget, TargetClass, location_target
from boardwatch.rank.role_gate import (
    RoleVerdict,
    ZeroSignalVerdict,
    taxonomy_role_verdict,
    zero_signal_verdict,
)
from boardwatch.rank.role_taxonomy import declared_field, load_role_taxonomy
from boardwatch.rank.seniority_gate import (
    SeniorityVerdict,
    TargetBand,
    build_token_probe,
    seniority_verdict,
)
from boardwatch.rank.slate_order import (
    IN_BAND,
    OLD,
    OPEN,
    REST,
    SLATE_NEW_DAYS,
    age_band,
    cut_group,
    judged_group,
    slate_part,
    unread_entry_title,
)
from boardwatch.rank.sponsors import (
    SPONSORS_FILENAME,
    SponsorIndex,
    facts_need_sponsorship,
    load_sponsor_index,
)
from boardwatch.rank.tenant_assumptions import TenantAssumptionTally, ungrounded_reasons
from boardwatch.rank.title_band import load_entry_tier, profile_target_band
from boardwatch.store.app_state import get_digest_cursor
from boardwatch.store.application_destinations import effective_apply_url, verified_application_url
from boardwatch.store.application_limit_queries import SlateLimits
from boardwatch.store.applications import applied_job_ids
from boardwatch.store.delivery_queries import (
    EMPTY_BODY_HASH,
    delivered_cross_host_keys,
    delivered_open_posting_ids,
    requisition_holder_urls,
    standing_board_cross_host_keys,
    standing_slate_keys,
)
from boardwatch.store.dormant_boards import dormant_board_posting_ids
from boardwatch.store.identity_queries import (
    identities_complete,
    load_identities,
    load_identity_inputs,
)
from boardwatch.store.lane_twins import (
    deliveries_of,
    evidence_for,
    is_copy,
    lane_postings,
    open_copies,
    possible_holders,
    proven_different,
    text_copies,
)
from boardwatch.store.ledger_queries import live_dispositions, record_disposition
from boardwatch.store.owner_holds import owner_holds
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.quarantine_queries import live_quarantine
from boardwatch.store.queries import (
    current_posting_version_ids,
    first_seen_since_clause,
    get_profile,
    jobapps_employer_url,
    open_empty_body_posting_ids,
)
from boardwatch.store.queue_state import skipped_job_ids
from boardwatch.store.regroup import job_anchors, protected_job_ids, queue_action_job_ids
from boardwatch.store.run_funnel_queries import posting_ids_judged_this_run
from boardwatch.store.shared_ads import shared_ad_posting_ids
from boardwatch.store.tables import (
    companies,
    extractions,
    posting_events,
    posting_identities,
    posting_versions,
    postings,
)

console = Console()


class NoProfileError(Exception):
    pass


@dataclass(frozen=True)
class RankedPosting:
    posting_id: int
    title: str
    company: str
    score: Score
    why: str
    verdict: str | None = None  # the current profile's eligibility verdict, None if unevaluated
    role: RoleVerdict = "uncertain"  # title role gate; "out_of_field" is hidden unless asked for
    role_reason: str = ""
    # The zero-signal rule's own verdict, twin fields in the same shape as `band`/`band_reason`:
    # the verdict is a closed catalog for machines, the reason is the text that decided it for
    # humans. `"veto"` reaches `visible` only through `--include-zero-signal`; `"unmeasured"` is
    # an ordinary visible row that carries WHY the rule could not fire on it, so a fail-open is
    # readable per-row and not only as a count.
    zero_signal: ZeroSignalVerdict = "pass"
    zero_signal_reason: str = ""
    # T473: a new-grad software title the role gate read as `uncertain` (`unread_entry_title`). The
    # gate backlog judges it first, and once cleared it ranks in tier 0.
    unread_entry: bool = False
    # Title seniority gate (D-246). "above_band" is hidden unless asked for; "uncertain" is
    # counted and passed through, so it reaches the shortlist carrying the text that abstained.
    band: SeniorityVerdict = "in_band"
    band_reason: str = ""
    # The survivor this posting was suppressed in favour of. Set only when the row is
    # surfaced by the `--include-duplicates` drain; a normally-visible posting has None.
    duplicate_of: int | None = None
    # The live ledger disposition that suppressed this row, set only when it is surfaced by the
    # `--include-handled` drain (P6 slice 2). A normally-visible posting has None.
    handled_as: str | None = None
    # The application status that suppressed this row, set only when it is surfaced by the
    # `--include-applied` drain (P6 slice 3). A normally-visible posting has None.
    applied_as: str | None = None
    # The hard-filter clause that vetoed this row, set only when it is surfaced by the
    # `--include-hard-filter` drain. A normally-visible posting has None. Twin fields, the
    # same shape as `band`/`band_reason`: the clause is a closed catalog for machines, the
    # reason is the text that decided it for humans.
    hard_filter: HardFilterClause | None = None
    hard_filter_reason: str = ""
    # The lead holding this row's `(company_id, normalized_title, content_hash)` allowance.
    # **It may be a lead from an EARLIER run, not one on this run's slate (D-439)** — the cap
    # is seeded from the standing queue, so the blocker is whatever is already in front of the
    # owner. It is therefore not guaranteed to appear in this call's `visible`, and a reader
    # resolving it may have to look the posting up rather than find it above. That is the
    # honest cost of the seed; the alternative is a cap that cannot say what blocked a row.
    # It used up this row's `(company_id,
    # normalized_title, content_hash)` allowance, set only when it is surfaced by the
    # `--include-slate-cap` drain. A normally-visible posting has None. Carries the
    # survivor's posting_id rather than a bare bool for the same reason `duplicate_of`
    # does: a cap the operator cannot trace to the row that displaced it is not auditable.
    slate_capped_by: int | None = None
    # A lead holding this row's `(company_id, normalized_title, canonical locations)` allowance
    # under the CLUSTER cap (T73), set only when the row is surfaced by the
    # `--include-cluster-cap` drain. A normally-visible posting has None.
    #
    # Mutually exclusive with `slate_capped_by` by construction — the slate cap `continue`s
    # first — and that ordering is the attribution: a byte-identical JD is reported as the
    # stronger claim it is, and this field means only "the same role at the same place, twice
    # already". Carries `holders[0]`, the first of the (up to two) leads that took the
    # allowance in slate order, for the same reason `slate_capped_by` carries an id rather
    # than a bool: a cap the operator cannot trace to a row is not auditable. One id is
    # enough to locate the group — company, title and place are all shared.
    cluster_capped_by: int | None = None
    # The EMPLOYER-BOARD posting that made this lane copy redundant (D-498 rule (a)), set only
    # when the row is surfaced by the `--include-lane-copy` drain. A normally-visible posting
    # has None. Carries an id rather than a bool for the reason every other drain field does: a
    # suppression the operator cannot trace to the row that displaced it is not auditable.
    lane_copy_of: int | None = None
    # The ranker's tier (`_rank_tier` in `rank_open_postings`), stamped on the row that was sorted
    # by it so the run's slate cut reads the SAME tier rather than a second copy of the rules:
    # 0 = entry-marked in-field title, 1 = decided `eligible` + in-field, 2 = `uncertain` +
    # in-field, 3 = the rest.
    tier: int = 3
    # Where the judge's standing readings put the row inside its tier (`slate_order.judged_group`,
    # T449). The same for every row while `gate.seniority_hold` is off, so it orders nothing then.
    judged: int = OPEN
    # When the job was found (`slate_order.age_band`), and the part of the list that puts it in
    # (`slate_order.slate_part`, T489): the first term of the sort, before the tier.
    age: int = OLD
    part: int = 3


@dataclass(frozen=True)
class RankedResults:
    """The shortlist plus every count needed to account for the postings considered.

    `considered` and the drop counts exist so the funnel's shortlist stage can reconcile:
    `considered == len(visible) + skipped_not_new + hidden_hard_filter + hidden_non_swe +
    hidden_zero_signal + hidden_over_seniority + hidden_ineligible + hidden_duplicate +
    hidden_applied + hidden_handled + hidden_slate_cap + hidden_cluster_cap +
    hidden_lane_copy + hidden_requisition_twin + hidden_application_limit +
    hidden_shared_ad + hidden_dormant_board + hidden_below_cutoff`. Each is its own counter,
    incremented where the posting actually leaves, never a remainder by subtraction —
    a remainder cannot catch a `continue` that forgot to count, which is the only way this
    identity realistically breaks (P0 item 3).

    `uncertain_band` and `signal_unmeasured` are NOT in that identity and must never be added
    to it. They are **reported abstain rates, not drops**: the postings they count are in
    `visible`, already accounted for there, so folding either in would double-count them and
    break reconciliation. They exist because the keystone invariant says a rule that cannot
    fire has to be visible as a number rather than as silence.

    That `considered` is `len(rows)` rather than that sum is a **code-review invariant, not a
    tested one**: the loop's exits are exhaustive, so rewriting it as the sum is behaviourally
    identical on every valid input and no test can tell them apart. It still matters — with
    `len(rows)` a single deleted counter is caught; with the sum it is self-consistent and
    invisible.

    **A new drop bucket has AT LEAST 27 hand-maintained mirror sites and only three of them are
    checked by anything.** Stated as a floor, not a count: this number has now been corrected
    upward by four successive reviews (six → 21 → 27), and the revision that said 21 enumerated
    only 19 of them. Nineteen sites are inside this file alone — the identity prose above, this
    paragraph, the dataclass field, the counter init, the increment and its `continue`, the
    `rank_open_postings` signature, the `return RankedResults(...)` mapping, the `RankedPosting`
    twin fields, `_why_cell`, the JSON payload keys, the `select(...)` columns, the
    `_print_hidden_notices` signature and its notice, the empty-result early-return guard, the
    typer option, and **four** call sites threading the flag. The rest live in
    `pipeline/runner.py`, `reports/run_funnel.py` (twice), `cli/run_cmd.py::_shortlist_line`,
    `reports/notify.py`, `reports/stats.py`, `cli/show_cmd.py`, and `reports/manifest.py`.
    The full enumeration, including the sites deliberately NOT touched and why, is in
    `docs/superpowers/plans/2026-08-19-seniority-gate.md` and the spec it cites.

    `hidden_zero_signal` walked that list and reached every site except one, deliberate: the
    empty-result early-return guard — which `hidden_hard_filter`, `hidden_duplicate`,
    `hidden_handled` and `hidden_applied` also skip, because `_print_hidden_notices` runs on
    that path regardless and the bucket is therefore never silent.

    `reports/notify.py` IS one of the sites, and the reverse was claimed here first: that its
    digest re-derives the role gate from the title alone and has no extraction row to read.
    It has one — it selects `extractions.c.json` through the same outer join and scores from
    it — so the rule is computable there, and without it `notify` would push a posting `top`
    refuses to show and advance its cursor past it, on 35.9% of `uncertain` postings.
    `reports/stats.py` is a site for the same reason `hidden_non_swe` is: it re-derives this
    chain IN ORDER, so a posting that is zero-signal is not also counted as over-band.

    The stage `reconciled` identities catch a miss in the `Drop` lists and in the `runner.py`
    mapping — at runtime, not statically. **Nothing catches a miss in `_shortlist_line`**, which
    is the operator's only one-line summary, so that one is covered by a test instead
    (`test_the_operator_summary_line_names_both_new_buckets`).
    """

    visible: list[RankedPosting]
    hidden_ineligible: int
    hidden_non_swe: int = 0
    # Dropped because NEITHER the title nor the body carried any recognised signal: the role
    # gate abstained (`uncertain`) AND there was a body AND its taxonomy extraction ran and
    # recognised exactly zero terms. A genuine DROP and part of the identity above, modelled on
    # `hidden_over_seniority`. Drained by `--include-zero-signal`. A posting with an EMPTY body
    # or NO extraction row is never counted here — both land in `signal_unmeasured` and ship.
    hidden_zero_signal: int = 0
    # Dropped by the title seniority gate: the title names a band above `target_seniority_band`
    # (D-246). Only a confident word, roman numeral, or bound-scheme hit lands a posting here —
    # everything else abstains into `uncertain_band` and stays visible. Drained by
    # `--include-over-seniority`, and inert entirely while the target band is `any`.
    hidden_over_seniority: int = 0
    # The seniority gate's abstain rate: titles carrying a level token it could not resolve,
    # because no scheme is bound for the company or the rung is outside the bound scheme.
    # REPORTED, NEVER DROPPED, and deliberately NOT part of the reconciliation identity above —
    # these postings are in `visible` and are already accounted for there. A rule that cannot
    # fire is a monitoring failure, so this is surfaced as a number rather than as silence.
    uncertain_band: int = 0
    # The zero-signal veto's abstain rate: `uncertain`-titled postings whose body signal could
    # not be READ, because the JD body is empty, or no taxonomy extraction exists at the current
    # version, or its payload carries no skills list. REPORTED, NEVER DROPPED, and NOT part of the
    # reconciliation identity above — these postings are in `visible` already. It exists because
    # `hidden_zero_signal == 0` is otherwise ambiguous between "no such posting" and "the
    # extraction backfill is not running, so the gate is inert", and an inert gate that looks
    # like a clean one is the monitoring failure the keystone invariant forbids.
    signal_unmeasured: int = 0
    # The role gate's abstain rate: postings it could not classify because the user has no role
    # taxonomy (`missing_profile_field:role_taxonomy`, P2 item 8). REPORTED, NEVER DROPPED, and
    # NOT part of the reconciliation identity above — these postings are in `visible` already.
    # Equal to `considered` on an install that never answered the onboarding question, which is
    # exactly the inert gate the keystone invariant says must read as a number.
    role_unmeasured: int = 0
    # Titles carrying SOME seniority signal while the gate was inert
    # (`target_seniority_band == 'any'`). The gate short-circuits on `any` before
    # parsing, so `uncertain_band` and `hidden_over_seniority` are structurally 0
    # there — without this counter, 'inert' is indistinguishable from 'nothing to
    # gate' and the operator is never told the feature exists.
    band_tokens_seen_while_inert: int = 0
    # Postings the ranker looked at: open postings joined to their company. Measured
    # independently of the loop below, which is what lets the identity above fail.
    considered: int = 0
    # Vetoed before the role gate or any score. FOUR clauses, and at least two of them fire
    # live: `exclude_titles` in both modes, plus remote-only, the hard US location gate and the
    # foreign-ad title marker when `location_filter_mode` is `hard` (D-251, D-264). The former
    # comment here claimed two clauses with one never observed, citing a 2026-08-06 measurement
    # taken when the mode was `soft` and two of the clauses did not exist; D-265 corrected the
    # same sentence in the funnel note and left this one. Drained by `--include-hard-filter`,
    # which is unbounded by the rank cutoff (owner's ruling: 59% of the corpus is exactly where a
    # silently truncated audit would hide).
    hidden_hard_filter: int = 0
    # Cleared every filter but ranked outside `limit`. The bucket that did not exist before
    # item 3: on a real run at --top 5, 4,442 postings left here and appeared in no counter at
    # all. (The larger 11,517 went out through hidden_hard_filter, also uncounted before.)
    hidden_below_cutoff: int = 0
    # The `in_field` postings among `hidden_below_cutoff`, in rank order, each as `(posting_id,
    # current posting_version_id)`: the gate backlog's candidates (`gate.backlog_budget`). The
    # version id is the one this ranking already loaded, so the backlog's freshness read needs no
    # second pass over the bodies. Threaded out, not counted — it is NOT part of the identity
    # above, whose bucket already counts every one of them.
    below_cutoff_in_field: tuple[tuple[int, int], ...] = ()
    # The new-grad software titles among them whose role the gate could not read (T473), in the
    # same shape: the backlog judges these before any other candidate.
    below_cutoff_unread_entry: tuple[tuple[int, int], ...] = ()
    # The postings among `hidden_below_cutoff` a judge has cleared, in rank order: good jobs that
    # wait for a slate place (T489), without the copies the slate holds back too and without those
    # over their employer's application limit. Threaded out, not counted, like the two above; a
    # place the run cannot fill from the slate is filled from here (`readmit`, T511).
    below_cutoff_cleared: tuple[RankedPosting, ...] = ()
    # Narrowed away by `--new`. A scoping choice rather than a rejection, kept as its own
    # bucket so the identity holds for `top --new` too instead of only for the pipeline.
    skipped_not_new: int = 0
    # Suppressed as a provable duplicate of a surviving posting (P6 slice 1). Only
    # `exact_quad` can land a posting here, and only when identities are COMPLETE — a
    # partial backfill suppresses nothing. Drained by `--include-duplicates`.
    hidden_duplicate: int = 0
    # The delivery slate cap (D-345). Rows that cleared every filter, were inside the rank
    # cutoff, and were displaced only because a byte-identical JD from the same company and
    # title already held a slot — **either on this run's slate or already in the owner's queue
    # (D-439)**, which are different deferrals: the first drains on the next run, the second when
    # the owner applies to or skips the lead they have. Its own bucket and never folded into
    # `hidden_duplicate`: that one is gated on identity completeness and means the dedup
    # subsystem elected a survivor, which is a claim this cap deliberately does not make.
    #
    # This count IS the number of delivery slots the cap freed, exactly — a capped row does
    # not increment `kept`, so each one is refilled from further down the ranking.
    hidden_slate_cap: int = 0
    # How many of `hidden_slate_cap` were blocked by a lead ALREADY IN THE QUEUE rather than by
    # one delivered on this run. **A strict subset of `hidden_slate_cap` and NOT in the identity
    # above** — the same shape as `hidden_handled_this_run` and its siblings, which are also
    # reported dimensions of a bucket rather than buckets of their own.
    #
    # It exists because D-439 changed what the parent counter MEANS without changing the
    # counter. Before it, every capped row re-entered on the next run and the number needed no
    # qualification. Now the two halves wait on different events — the next run, or the owner
    # actioning a lead they already hold — and a single number cannot say which. A queue the
    # owner has stopped draining shows up here as this subset rising while the parent stays
    # flat; folded together, that is invisible.
    hidden_slate_cap_standing: int = 0
    # The delivery CLUSTER cap (T73). Rows that cleared every filter, were inside the rank
    # cutoff, and were displaced only because `CLUSTER_CAP_PER_KEY` leads for the same
    # `(company_id, normalized_title, canonical locations)` already held slots on this run's
    # slate. Its own bucket and **never folded into `hidden_slate_cap`**: that one asserts a
    # byte-identical JD is already in front of the owner, which is a strictly stronger claim
    # than this one makes, and the reader acts differently on the two — a byte-identical twin
    # is redundant, whereas a third opening for one role in one city may well be worth seeing
    # once the first two are actioned. The slate cap `continue`s first, so a row caught by
    # both is attributed to it and never counted twice.
    #
    # Like `hidden_slate_cap` this count IS the number of delivery slots freed, exactly: a
    # capped row does not increment `kept`, so each one refills from further down the ranking.
    # Also like it, NO `seen` row is written, so the row ranks again — a DEFERRAL, not a
    # suppression, and the re-entry path is by construction. Unlike it the cap is NOT seeded
    # from the standing queue, so the deferral ends on the next run whatever the owner does;
    # that is the pre-D-439 semantics and it is deliberate at a cap of 2, where the group
    # bleeds two members per run instead of taking a whole slate at once.
    hidden_cluster_cap: int = 0
    # D-498 rule (a): a LANE copy of a job whose employer-board copy is in the same `cross_host`
    # group and is either on this slate or standing in the owner's queue. A genuine DROP and part
    # of the identity above.
    #
    # **Never folded into `hidden_duplicate`.** That bucket asserts the dedup subsystem elected a
    # survivor under a SUPPRESSING identity kind; `cross_host` suppresses nothing and this makes
    # no identity claim at all -- it says only that the employer's own rendering of this job is
    # already in front of the owner, so the aggregator's copy of it is not worth a second slot.
    # Not gated on identity completeness, so 0 here means 0.
    hidden_lane_copy: int = 0
    # D-654: the same EMPLOYER REQUISITION as a posting delivered or applied to, or as one already
    # on this slate (`lanes.dereference.requisition_key`). A genuine DROP and part of the identity
    # above. Never folded into `hidden_duplicate` (no dedup survivor is elected) or into
    # `hidden_lane_copy` (it reaches board-vs-board pairs: one Oracle requisition on two sites).
    # T514: also a LANE copy whose requisition the employer's own board posting states, where every
    # open board posting of it reads `ineligible` (rules or judge): already answered for.
    hidden_requisition_twin: int = 0
    # T451: the job's own text limits applications to its employer and every place is taken.
    # Like the caps above: no `seen` is written, so the lead ranks again when a place opens.
    hidden_application_limit: int = 0
    # An aggregator ad whose text is under many employer names (`store/shared_ads.py`). No `seen`
    # is written, so it ranks again when that stops being true.
    hidden_shared_ad: int = 0
    # T452: an old job on a watched board with no sign of use for `dormant_board_days`. No `seen` is
    # written, so it ranks again when the board posts.
    hidden_dormant_board: int = 0
    # Whether the dedup gate was actually open. Defaults to False, the noisy direction: a
    # caller that forgets to set it gets "suppression disabled" rather than silently
    # claiming the subsystem ran. `hidden_duplicate == 0` on its own is ambiguous — it means
    # either "no duplicates found" or "dedup never ran" — and nothing in the shipped
    # automated path writes identities, so the second case is the common one.
    identities_are_complete: bool = False
    # Suppressed by a live ledger disposition — the job was already built, already refused, or
    # surfaced recently enough to still be inside its `seen` TTL (P6 slice 2). Drained by
    # `--include-handled`, and unlike `hidden_duplicate` this bucket is NOT gated on identity
    # completeness: a disposition is a record of a decision this program made, and it governs
    # whether or not dedup is currently running.
    hidden_handled: int = 0
    # Suppressed because the job already carries a SUBMITTED application (P6 item 5). Sits ahead
    # of the ledger because it is the stronger fact and the one that never lapses: a `seen`
    # disposition expires and a `built` one is a decision this program took, whereas an
    # application is a decision the OPERATOR took, outside the program, and no policy stamp can
    # make it stale. Drained by `--include-applied`, and by `track status <id> withdrawn`, which
    # moves the row out of `APPLIED_STATUSES` at the source.
    hidden_applied: int = 0
    # Run-scoped twins of the four SUPPRESSION drops, restricted to postings this run judged
    # (`eligible`/`uncertain`, run_id-attributed). Diagnostics for the B5 zero-output guard —
    # deliberately NOT part of the `considered == Σ drops` reconciliation identity above. `dead`
    # is the runner's liveness fate and lives there, not here.
    judged_this_run_ids: frozenset[int] = frozenset()
    hidden_handled_this_run: int = 0
    hidden_applied_this_run: int = 0
    hidden_duplicate_this_run: int = 0
    # The duplicate groups this run resolved, threaded out so the pipeline can project them onto
    # canonical jobs without recomputing dedup over the corpus a second time. Empty when
    # identities are incomplete, which is the same condition that leaves `hidden_duplicate` at 0.
    suppressions: tuple[Suppression, ...] = ()
    # T185 (DESIGN-T183 A2): whether each ranker gate's decisions rested on the tenant's own
    # profile data. Reported only, never read back into a decision. `None` from a caller that
    # never ranked.
    tenant_assumptions: TenantAssumptionTally | None = None
    # Where direct and other leads left the ranked list, by tier (D-674's share). Reported only,
    # never read back into a decision. `None` from a caller that never ranked. Excluded from `==`:
    # it is a record of how the ranking went, not part of what was ranked.
    direct_share: DirectShareTally | None = field(default=None, compare=False)
    # The routes the share classified with; `None` where it classified nothing. A caller that
    # routes a lead again later in the same run uses these, not a fresh read of the file.
    direct_routes: ApplyRoutes | None = field(default=None, compare=False)
    # The canonical jobs this call put in front of the user, in rank order. Populated whether or
    # not the `seen` write actually happened, so a caller that ranked with `record_surfaced=False`
    # can record the decision at the point it genuinely takes one (the pipeline, after tailoring).
    surfaced_job_ids: tuple[int, ...] = ()


def readmit(
    ranked: RankedResults, settled: Sequence[RankedPosting], job_ids: Sequence[int]
) -> RankedResults:
    """`ranked` with the waiting jobs a run took back counted as on the list again (T511).

    `settled` are postings of `below_cutoff_cleared` the run got a final answer for (delivered,
    gone or rejected), so each leaves `hidden_below_cutoff` and joins `visible`, where the run's
    own buckets account for it. `job_ids` are the canonical jobs it puts in front of the user.
    """
    ids = {posting.posting_id for posting in settled}
    tally = ranked.direct_share
    if tally is not None and tally.state == "measured":
        for posting in settled:
            tally.readmit("capped_by_top_n", posting.tier, posting.posting_id)
    return replace(
        ranked,
        visible=[*ranked.visible, *settled],
        below_cutoff_cleared=tuple(
            p for p in ranked.below_cutoff_cleared if p.posting_id not in ids
        ),
        hidden_below_cutoff=ranked.hidden_below_cutoff - len(settled),
        surfaced_job_ids=(*ranked.surfaced_job_ids, *job_ids),
    )


SLATE_CAP_PER_KEY = 1
"""How many leads may share one `(company_id, normalized_title, content_hash)` (D-345, D-439).

A DELIVERY cap, not an identity claim and not a suppression. Run 129 spent 9 of its 10 slots on
one CGS Federal requisition split across nine cities: one company, one normalized title, one
byte-identical `content_hash`, and nothing suppressed it because `exact_quad` — the only
suppressing identity kind — includes `locations`.

**This is categorically not D-295**, which was `company_title_location` IDENTITY suppression and
was refused three times. Nothing here asserts two postings are the same job, nothing is
suppressed permanently, and no `IDENTITY_ALGORITHM_VERSION` bump or ledger migration is implied.
A capped row is never recorded `seen`, so it ranks again — the re-entry path is by construction and
this quarantine needs no scheduled drain.

**The cap is seeded from the STANDING QUEUE as well as the current slate (D-439), and that changes
WHEN the deferral ends, not what the cap claims.** Originally it carried nothing forward, so the
deferral lasted exactly one day and the group delivered its next member on the next run regardless
of whether the owner had looked at the first. Over runs that accumulates: 49 exact-key groups
holding 84 redundant standing leads, one delivering on six consecutive runs, every run respecting
the cap. Seeded, a second copy of a byte-identical JD is withheld until the first is `applied` or
`skipped` — which is exactly when a second copy becomes useful.

Why 1, measured over runs 119-129's 110 delivered leads rather than argued: this key at N=1 frees
9 slots and fires on exactly two runs (r120:1, r129:8) with ZERO collateral. The looser
`(company, title)` key at N=1 frees 10 but wrongly drops one of run 125's two Evlo AI
`mobile engineer ios android` leads, which carry DIFFERENT content hashes and are two genuinely
distinct JDs. Requiring the hash is what buys the zero-collateral result.
"""


CLUSTER_CAP_PER_KEY = 2
"""How many leads may share one `(company_id, normalized_title, canonical locations)` per slate.

A RANKING cap (T73, owner-ruled 2026-09-07), explicitly **not** a suppressor and **not** an
identity claim. It exists because `SLATE_CAP_PER_KEY`'s key includes `content_hash`, so the one
shape it structurally cannot see is a single opening EXPRESSED SEVERAL WAYS. Run 10 spent 5 of
its 40 delivered slots on one Goldman Sachs Dallas security-engineering cluster: one company,
one normalized title, one city, titles differing only in "Engineering -" versus "Engineering
Division -" and an en-dash, and five bodies of 3343 / 4321 / 3839 / 3938 / 2756 bytes. Five
different hashes, so the exact-key cap read them as five distinct requisitions and delivered all
five.

**Why 2 and not 1.** A limit of 1 would collapse groups that are REAL — Capital One's "Lead
Software Engineer, Full Stack" x42 and RTX's "Production Operator" x75 are genuinely separate
openings, and a `company_title_location` SUPPRESSOR was measured and REJECTED for exactly that
reason (D-295, refused three times). Two keeps the cheapest evidence that a group is real (a
second lead ships, and the owner can compare them) while refusing to let one cluster take a
slate. **Nothing here is dropped and nothing is asserted to be the same job**; no
`IDENTITY_ALGORITHM_VERSION` bump, no `rules_hash` or `engine_version` movement, no ledger write.

**The location component is `posting_identity.normalized_locations`, reused rather than
reinvented, and the choice of the WHOLE canonical list over a "primary" location is
load-bearing.** It is the same component the `company_title_location` identity keys on, so the
cap and the refused suppressor at least agree about what "same place" means. `locations[0]` — the
reduction `delivery/api.py` renders as the queue's primary location — was rejected because list
ORDER IS NOT IDENTITY (`normalized_locations`' own docstring says so): a provider that reorders
one requisition's cities between scans would give two copies of it different keys, so the cap
would miss, and a 20-city posting would collide with a Dallas-only one, so the cap would fire on
unrelated leads. The canonical list is order-insensitive, case-folded and office-alias-folded,
which is what the Goldman cluster needs (all five say exactly "Dallas, TX") and what the
42-location Capital One group needs (different lists, different keys, untouched).

**A posting naming NO location is NOT KEYED and can never be capped.** `normalized_locations`
returns `None` for absence rather than an `"[]"` sentinel precisely so location-less postings do
not all become equal to each other; keying them would collide unrelated requisitions on an empty
component, and the cost of firing wrongly is a real lead nobody sees, while the cost of not
firing is one redundant slot. Same fail-open direction, and for the same reason, as the empty
`normalized_title` and `EMPTY_BODY_HASH` guards on the exact-key cap.

**There is deliberately no body guard here.** The exact-key cap needs one because a body-less JD
makes its byte-identical claim false; this cap makes no claim about the body at all, so a
body-less posting is an ordinary member of its company/title/place cluster.
"""



def _location_class_memo(
    memo: dict[tuple[str, ...], TargetClass | None],
    target: LocationTarget,
    locations: tuple[str, ...],
) -> TargetClass | None:
    """`target.classify` once per distinct location tuple within one ranking pass."""
    if locations not in memo:
        memo[locations] = target.classify(locations)
    return memo[locations]

def _entry_body_marked(
    engine: Engine,
    scored: Sequence[RankedPosting],
    version_ids: Mapping[int, int],
    tier: FieldTier,
) -> set[int]:
    """Postings whose current body earns the entry tier, for the rows whose title cannot decide it.

    Bodies stream through one at a time and only the answer is kept. A version row is immutable,
    so reading it by id on this later connection returns the body the ranker's snapshot named.
    """
    posting_by_version = {
        version_ids[p.posting_id]: p.posting_id
        for p in scored
        if p.role == "in_field"
        and p.posting_id in version_ids
        and not tier.has_entry_veto(p.title)
        and not tier.has_entry_marker(p.title)
    }
    marked: set[int] = set()
    with engine.connect() as conn:
        for chunk in id_chunks(sorted(posting_by_version)):
            for row in conn.execute(
                select(posting_versions.c.id, posting_versions.c.body_text)
                .where(posting_versions.c.id.in_(chunk))
            ):
                if tier.has_entry_body_marker(row.body_text):
                    marked.add(posting_by_version[row.id])
    return marked


def interleave_direct(
    ranked: Sequence[RankedPosting],
    is_direct: Callable[[RankedPosting], bool],
    share: float,
    *,
    reserved: dict[int, int] | None = None,
) -> list[RankedPosting]:
    """Reserve `share` of each tier's positions for direct-apply leads, by REORDERING only.

    Walks a list already sorted by `(part, tier, judged, -score)` one part and tier at a time, with
    the leads the judge has not cleared (`judged == REST`, T449) apart from the others: the share
    lifts a direct lead nobody has judged yet over a cleared aggregator copy, never one already read
    above band. At position `p` of a run it takes the next direct lead while
    `direct_taken < share * (p + 1)` and direct leads remain, and otherwise the best remaining lead
    of either kind. Each kind keeps its own order, so a shortage of direct leads leaves the slots
    to the rest and no slot goes unused.

    It never moves a lead across a tier (`runner._slate_size` reads tier 0-1 as a prefix of the
    list) and never drops one, so every filter, counter and refill after it sees the same
    postings: only their order differs. At `share <= 0` the input order is returned unchanged.

    `reserved`, when given, is filled with how many positions of each tier the share rule itself
    claimed (the `d < share * (p + 1)` clause held). It only counts: the order is the same with
    and without it.
    """
    if share <= 0:
        return list(ranked)

    def run(posting: RankedPosting) -> tuple[int, int, bool]:
        return posting.part, posting.tier, posting.judged == REST

    out: list[RankedPosting] = []
    start = 0
    while start < len(ranked):
        stop = start
        while stop < len(ranked) and run(ranked[stop]) == run(ranked[start]):
            stop += 1
        # (index in the run, lead): the index lets "best remaining" compare the two queues' heads.
        direct = [(i, r) for i, r in enumerate(ranked[start:stop]) if is_direct(r)]
        rest = [(i, r) for i, r in enumerate(ranked[start:stop]) if not is_direct(r)]
        d = o = 0
        for position in range(stop - start):
            if d < len(direct) and (
                d < share * (position + 1) or o >= len(rest) or direct[d][0] < rest[o][0]
            ):
                if reserved is not None and d < share * (position + 1):
                    tier = ranked[start].tier
                    reserved[tier] = reserved.get(tier, 0) + 1
                out.append(direct[d][1])
                d += 1
            else:
                out.append(rest[o][1])
                o += 1
        start = stop
    return out


def move_last(
    ranked: Sequence[RankedPosting], is_last: Callable[[RankedPosting], bool]
) -> list[RankedPosting]:
    """Move the `is_last` leads of each part, tier and judged group behind the last other lead of
    that group, by REORDERING only (D-716, T468).

    By group and not by tier: a lead the judge cleared must not wait behind one it read above level
    because of the site it is on. The other leads keep their order, so the direct share's
    interleave survives among them. Like `interleave_direct`, it never moves a lead across a tier
    and never drops one.
    """
    out: list[RankedPosting] = []
    start = 0
    while start < len(ranked):
        stop = start
        while stop < len(ranked) and (
            (ranked[stop].part, ranked[stop].tier) == (ranked[start].part, ranked[start].tier)
        ):
            stop += 1
        others = [r for r in ranked[start:stop] if not is_last(r)]
        done = 0
        for group in (IN_BAND, OPEN, REST):
            # The share lifts open direct leads in among the cleared ones, so a group's others are
            # not one block: its listed hosts go behind the last of them.
            end = max((i + 1 for i, r in enumerate(others) if r.judged <= group), default=0)
            out += others[done:end]
            out += [r for r in ranked[start:stop] if is_last(r) and r.judged == group]
            done = end
        start = stop
    return out


def _active_sponsor_index(
    settings: Settings, facts: Facts, output_console: Console
) -> SponsorIndex | None:
    """The index when the tie-break applies, else None (and then no file has been read).

    Active means the profile declares `needs_sponsorship` true AND the tenant's index has records.
    The data file's presence is the second switch: it is local to the tenant, so it is not a
    `Settings` field. A missing file is silent; one that exists but cannot be used is said once.
    """
    if not facts_need_sponsorship(facts):
        return None
    index = load_sponsor_index(settings.config_dir)
    if index.problem is not None:
        if (settings.config_dir / SPONSORS_FILENAME).exists():
            output_console.print(
                f"sponsor history tie-break is inert: {index.problem}", markup=False
            )
        return None
    return index if index.records else None


def rank_open_postings(
    engine: Engine,
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int = 10,
    include_ineligible: bool = False,
    include_non_swe: bool = False,
    include_zero_signal: bool = False,
    include_over_seniority: bool = False,
    include_hard_filter: bool = False,
    include_duplicates: bool = False,
    include_slate_cap: bool = False,
    include_cluster_cap: bool = False,
    include_lane_copy: bool = False,
    include_handled: bool = False,
    include_applied: bool = False,
    only_new: bool = False,
    output_console: Console = console,
    progress_console: Console | None = None,
    run_id: int | None = None,
    record_surfaced: bool = True,
    profile_already_refreshed: bool = False,
    first_seen_since: datetime | None = None,
) -> RankedResults:
    """Rank the open corpus. `record_surfaced=False` ranks WITHOUT consuming the queue.

    The `seen` write makes ranking a mutation (D-103, owner's ruling), which is right for a caller
    that *delivers* a lead to somebody and wrong for one that merely needs the population.
    `eligibility gate request` (which judges the shortlist and hands it back) and the pipeline
    (which records its own dispositions after the tailor loop, so a crash cannot suppress a lead
    it never built) pass False, and so does the `top` command unless it is given `--record`
    (D-609). `surfaced_job_ids` is populated either way, so a caller that opts out can still
    record the decision once it has one.

    `profile_already_refreshed` (T164): the pipeline runs `refresh_profile_taxonomy` itself,
    before it reads the run's start identity, and passes the result through here so this call's
    `run_preflight` still prints the `taxonomy changed` line for a refresh it did not perform.
    """
    run_preflight(
        engine, settings, output_console, profile_already_refreshed=profile_already_refreshed,
        progress_console=progress_console, first_seen_since=first_seen_since,
    )
    stats = run_eligibility(
        engine, settings, output_console, run_id=run_id, progress_console=progress_console,
        first_seen_since=first_seen_since,
    )  # no-op on a null profile; before the check
    skill_taxonomy = load_taxonomy(settings.config_dir)
    version = skill_taxonomy.version
    # Loaded ONCE, beside the taxonomy, never per row: `role_verdict` is tuned to 0.30s over
    # 19,262 postings and the loop below runs ~27k times. `bindings` is user config keyed on
    # (provider, slug); resolving it to LevelScheme objects here means the loop does one dict
    # lookup instead of two. An unknown scheme name is dropped rather than raised on — the
    # binding file is hand-edited, and a typo must not take the whole shortlist down.
    catalog = load_leveling(settings.config_dir)
    schemes, _binding_warning = resolve_schemes(catalog, settings.config_dir)
    # The user's own role taxonomy, loaded once like the leveling catalog. `None` (no file) makes
    # the role gate abstain on every row; a malformed file raises here, typed, never defaulted.
    role_taxonomy = load_role_taxonomy(settings.config_dir)
    # The seniority word tier for the user's field; `None` (no tier shipped for it, or no
    # taxonomy) makes every title abstain `uncertain` rather than read software words.
    tier = field_tier(catalog, declared_field(role_taxonomy))
    now = now or utcnow()
    with engine.connect() as conn:
        profile_row = get_profile(conn)
        if profile_row is None:
            raise NoProfileError
        entry_tier = entry_first_tier(profile_target_band(profile_row), tier)
        profile = profile_view_from_row(profile_row, entry_tier)
        # The zero-signal rule's third input, read from the index and never from `body_text`. A row
        # with an empty body has an extraction row like any other (the preflight backfills
        # unconditionally), so this is the only thing that separates "read the body, found
        # nothing" from "there was no body".
        empty_bodies = open_empty_body_posting_ids(conn)
        rows = conn.execute(
            select(
                postings.c.id,
                postings.c.title,
                # The requisition-twin rule's input (D-654), read off the row the ranker already
                # loads. Keyed only for the rows that reach the slate, inside the fill loop.
                postings.c.url,
                effective_apply_url().label("apply_url"),
                verified_application_url().label("verified_url"),
                jobapps_employer_url().label("employer_url"),
                postings.c.posted_at,
                postings.c.first_seen_at,
                postings.c.locations_json,
                postings.c.remote_policy,
                companies.c.name.label("company_name"),
                # The slate cap's key (D-345). `company_id` rather than the company NAME
                # because two providers can spell one employer differently, and
                # `normalized_title` rather than `title` because one requisition's cities
                # sometimes reach us with the city appended to the title. `content_hash` is
                # what makes the claim falsifiable: equal hashes mean a byte-identical JD.
                postings.c.company_id,
                postings.c.normalized_title,
                postings.c.content_hash,
                # The seniority gate's binding key: a scheme is bound per company, and
                # (provider, slug) is the pair the store and the registry agree on.
                companies.c.provider,
                companies.c.slug,
                extractions.c.json.label("extraction_json"),
            )
            .join(companies, postings.c.company_id == companies.c.id)
            .outerjoin(
                extractions,
                (extractions.c.posting_id == postings.c.id)
                & (extractions.c.content_hash == postings.c.content_hash)
                & (extractions.c.kind == "taxonomy")
                & (extractions.c.engine_version == version),
            )
            .where(
                postings.c.status == "open",
                *([first_seen_since_clause(first_seen_since)]
                  if first_seen_since is not None else []),
            )
        ).all()
        progress = StageProgress("ranking", len(rows), console=progress_console)
        # The run computed the identity; reuse it rather than reload the catalog.
        version_ids = current_posting_version_ids(
            conn, [int(row.id) for row in rows] if first_seen_since is not None else None
        )
        # For the zero-signal rule: a withheld body was not read (T458).
        held = live_quarantine(conn)
        held_postings = {pid for pid, version_id in version_ids.items() if version_id in held}
        verdicts = current_verdicts(
            conn,
            list(version_ids.values()),
            stats.profile_hash,
            stats.rules_hash,
        )
        # The agent-lane final gate (§P5, task 1/2): a separate ledger, read through the SAME
        # judge-input key as the delivery queue and the run's lane split (T161). Freshness no
        # longer re-judges unchanged inputs, so no row is ever written under a new identity: an
        # identity-scoped read here would release every judge hide from ranking on the first
        # rules-only re-key, for good. Read-only, fail-open by construction: it tiers a persisted
        # `eligible` and hides a persisted `ineligible` (below); a missing or `uncertain` row
        # changes nothing.
        facts = engine_facts(profile_row.eligibility_facts_json, settings.config_dir)
        gate_verdicts = current_gate_verdicts(
            conn,
            list(version_ids.values()),
            facts,
            load_rules(settings.config_dir),
            model=settings.gate.model,
            effort=gate_effort_key(settings.gate.effort),
            target_band=profile_row.target_seniority_band,
        )
        # T449: read only while the hold is on, as the slate cut's order is (D-729). With it off an
        # above-band lead goes to the apply lane, so there is nothing to put last. A job the owner
        # marked "not above my level" (D-771) is a delivered one, which the ledger hides below.
        judged_first = settings.gate.enabled and settings.gate.seniority_hold
        gate_seniority = (
            current_level_readings(
                conn, list(version_ids.values()), facts, model=settings.gate.model,
                target_band=profile_row.target_seniority_band, config_dir=settings.config_dir,
            )
            if judged_first else {}
        )
        new_ids = _new_posting_ids(conn) if only_new else None
        # The leads ALREADY in front of the owner, keyed the way the slate cap keys a run
        # (D-439). Read here rather than in the fill loop so it costs one query, not one
        # per candidate, and inside the existing connection so no second reader is opened.
        applied = applied_job_ids(conn)
        standing_slate = standing_slate_keys(conn, applied=applied)
        # D-498 rule (a)'s seed: the `cross_host` keys an EMPLOYER-BOARD lead already standing in
        # the owner's queue holds. Read in the same connection and the same snapshot as the slate
        # seed above, for the reason that one gives — two reads are two snapshots, and a lead
        # actioned between them would leave one seed holding what the other had released.
        standing_board_keys = standing_board_cross_host_keys(
            conn, skipped=set(skipped_job_ids(conn))
        )
        # The delivered-twin rule's seed, in the same snapshot for the same reason.
        delivered_keys, delivered_ids = delivered_cross_host_keys(conn)
        # The requisition-twin rule's seed (D-654), in the same snapshot.
        requisition_urls, requisition_delivered = requisition_holder_urls(conn)
        # The lane copies those two seeds already hold, whatever else ranks this run. Decided
        # BEFORE the cutoff so a held copy never takes a slot (see the fill loop).
        held_lane_copies = (
            set()
            if include_lane_copy
            else _held_lane_copy_ids(
                conn,
                standing_board_keys=standing_board_keys,
                delivered_keys=delivered_keys,
                delivered_ids=delivered_ids,
            )
        )
    scored: list[RankedPosting] = []
    # posting_id -> slate key, absent for a posting that cannot be keyed (see below).
    slate_keys: dict[int, tuple[int, str, str]] = {}
    # posting_id -> CLUSTER key (T73), absent for a posting that cannot be keyed: no
    # `normalized_title`, or no location evidence at all. See CLUSTER_CAP_PER_KEY.
    cluster_keys: dict[int, tuple[int, str, str]] = {}
    # posting_id -> (source, employer evidence, verified destination), read at the slate.
    posting_urls: dict[int, tuple[str | None, str | None, str | None]] = {}
    application_urls: dict[int, str | None] = {}
    hidden_non_swe = 0
    hidden_zero_signal = 0
    signal_unmeasured = 0
    role_unmeasured = 0
    hidden_over_seniority = 0
    uncertain_band = 0
    band_tokens_seen_while_inert = 0
    skipped_not_new = 0
    hidden_hard_filter = 0
    # The band vocabulary is closed and `profile_cmd` is the only writer, which validates it
    # against exactly this Literal before persisting.
    target_band = cast(TargetBand, profile.target_seniority_band)
    # Built ONCE, and only when the gate is inert: on the `any` path the verdict short-circuits
    # before parsing, so this single alternation scan is the only way to tell the operator the
    # gate would have had something to say. `None` on every other path costs nothing.
    token_probe = (
        build_token_probe(tier, catalog) if target_band == "any" and tier is not None else None
    )
    tenant = TenantAssumptionTally(
        ungrounded_reasons(
            field=declared_field(role_taxonomy),
            taxonomy_field=skill_taxonomy.field,
            field_tiers=catalog.fields.keys(),
            target_seniority_band=target_band,
            seniority_hold=settings.gate.seniority_hold,
            target_countries=profile.target_countries,
        )
    )
    location = location_target(profile.target_countries)
    location_classes: dict[tuple[str, ...], TargetClass | None] = {}
    for row in rows:
        if new_ids is not None and int(row.id) not in new_ids:
            skipped_not_new += 1
            continue
        veto = hard_filter_verdict(
            row.title,
            list(row.locations_json or []),
            row.remote_policy,
            profile,
            settings.location_filter_mode,
        )
        # The location clauses run only in `hard` mode and only after `excluded_title` and
        # `remote_only` cleared, so a row either of those vetoed never reached them.
        clause = None if veto is None else veto.clause
        if settings.location_filter_mode == "hard" and clause in (
            None, "non_us_location", "foreign_ad_marker"
        ):
            tenant.observe("location", fired=clause == "non_us_location")
            # `hard_filter_verdict` puts the ad-marker check only to a posting whose location
            # is NOT confirmed in the target set, so a cleared in-target posting never reached it
            # and is not counted as considered there (T185 review). Memoised per location tuple:
            # the class was already computed once inside the veto, and most rows share a few.
            if clause == "foreign_ad_marker" or (
                clause is None and _location_class_memo(
                    location_classes, location, tuple(row.locations_json or [])
                ) != "in_target"
            ):
                tenant.observe("foreign_ad", fired=clause == "foreign_ad_marker")
        if veto is not None and not include_hard_filter:
            hidden_hard_filter += 1
            continue
        # The role gate is categorical, so it runs beside the score rather than inside it:
        # no title fuzz can rescue a "Deal Strategist". It is counted and reportable, never
        # a silent drop — a veto you cannot see is how a real job disappears unnoticed.
        role, role_reason = taxonomy_role_verdict(row.title, role_taxonomy)
        tenant.observe(
            "role",
            fired=role == "out_of_field",
            own_abstain=(
                # No taxonomy file at all: the gate could not read this user's field (T184).
                "missing_profile_field:role_taxonomy" if role == "unmeasured"
                else "role_uncertain" if role == "uncertain"
                else None
            ),
        )
        if role == "unmeasured":
            # Counted, never dropped: the gate had no taxonomy to read (see `role_unmeasured`).
            role_unmeasured += 1
        if role == "out_of_field" and not include_non_swe:
            hidden_non_swe += 1
            continue
        # The zero-signal rule (see `role_gate.zero_signal_verdict`): the title abstained AND
        # there was a body AND its extraction ran and recognised nothing. It sits HERE, beside
        # the role gate whose abstain it consumes, and reads `row.extraction_json` — which the
        # `select(...)` above already fetches, so that value is available at this point and no
        # read had to move. `skills` is derived from the same column ~20 lines below; that later
        # line is the SCORE's input and is deliberately left where it is. `body_empty` is a
        # boolean computed in SQLite by the same `select(...)`, so the emptiness check costs no
        # transfer of the body itself.
        zero_signal, zero_signal_reason = zero_signal_verdict(
            role, row.extraction_json, title=row.title,
            body_empty=int(row.id) in empty_bodies or int(row.id) in held_postings,
            taxonomy_field=skill_taxonomy.field, role_field=declared_field(role_taxonomy),
            entry_title=entry_tier is not None and entry_tier.states_entry(row.title),
        )
        tenant.observe(
            "zero_signal",
            fired=zero_signal == "veto",
            own_abstain="signal_unmeasured" if zero_signal == "unmeasured" else None,
        )
        if zero_signal == "unmeasured":
            # Counted, never dropped, for the same reason `uncertain_band` is: the rule could
            # not fire on this row, and an unreported abstain is exactly the monitoring failure
            # the keystone invariant exists to prevent.
            signal_unmeasured += 1
        if zero_signal == "veto" and not include_zero_signal:
            hidden_zero_signal += 1
            continue
        band, band_reason = seniority_verdict(
            row.title, schemes.get((row.provider, row.slug)),
            target_band, tier, catalog,
        )
        tenant.observe(
            "seniority_field",
            fired=band == "above_band",
            own_abstain=(
                "uncertain_band" if band == "uncertain"
                else "inert:target_seniority_band=any" if target_band == "any"
                else None
            ),
        )
        if token_probe is not None and token_probe(row.title):
            # Only built when the gate is inert; see build_token_probe.
            band_tokens_seen_while_inert += 1
        if band == "uncertain":
            # Counted, never dropped: the abstain rate is the keystone number, and an
            # unreported abstain is the monitoring failure this gate exists to prevent.
            uncertain_band += 1
        if band == "above_band" and not include_over_seniority:
            hidden_over_seniority += 1
            continue
        skills = set((row.extraction_json or {}).get("skills", []))
        score = score_posting(
            profile, skills, row.title, row.posted_at,
            list(row.locations_json or []), row.remote_policy,
            settings.weights, now, settings.recency_half_life_days,
            settings.zero_skill_coverage_prior,
            generic_title_tokens=generic_title_tokens_for(declared_field(role_taxonomy)),
        )
        why = why_summary(score, row.posted_at, now)
        # A BODY-LESS posting is uncappable, and this guard is the difference between the cap
        # and a fabrication. `content_hash` is NOT NULL and never empty, so its presence proves
        # nothing: every body-less posting hashes the empty string, so all 245 of them in the
        # live corpus carry the SAME `e3b0c442...` digest. Six `(company, title, hash)` groups
        # are already collisions of that kind — one of them a `software engineer frontend` pair
        # that could reach delivery — so capping on it would drop a genuinely distinct lead
        # while claiming its JD was byte-identical. Fail-open is the right direction here for the
        # same reason a span-less INELIGIBLE downgrades to ABSTAIN: the cost of not firing is a
        # duplicate slot, the cost of firing wrongly is a real lead nobody ever sees.
        #
        # `empty_bodies` is the set already read for the zero-signal rule; reused
        # rather than re-derived, and it is the precise condition — an empty `normalized_title`
        # (2 open postings) would collide the same way, so it is excluded too.
        # `content_hash != EMPTY_BODY_HASH` and NOT `not row.body_empty`, and the two are not the
        # same test. `body_is_empty()` strips only " \t\n\r\f\v", which does NOT strip U+00A0;
        # `content_hash` normalises with Python's Unicode-aware `\s`, which does. So a JD that is
        # only `&nbsp;` after extraction passes `body_empty` and hashes to the empty digest that
        # 245 body-less postings share — two unrelated requisitions at one company and
        # title would then be "byte-identical" to each other. Keying on the digest is the guard;
        # `body_empty` stays for the zero-signal rule, which asks a different question.
        if row.normalized_title and row.content_hash != EMPTY_BODY_HASH:
            slate_keys[int(row.id)] = (
                int(row.company_id), row.normalized_title, row.content_hash,
            )
        # The CLUSTER key (T73), computed HERE beside the slate key so both caps read the same
        # row once. `normalized_locations` is the `company_title_location` identity's own
        # location component, reused rather than reinvented; it returns None for a posting with
        # no location evidence, and a None key is simply not stored, so such a posting is never
        # capped and never collides with another location-less one. No body guard: this cap
        # makes no claim about the JD. See CLUSTER_CAP_PER_KEY for the full reasoning.
        locations_key = normalized_locations(list(row.locations_json or []))
        if row.normalized_title and locations_key is not None:
            cluster_keys[int(row.id)] = (
                int(row.company_id), row.normalized_title, locations_key,
            )
        posting_urls[int(row.id)] = (row.url, row.employer_url, row.verified_url)
        application_urls[int(row.id)] = row.apply_url
        scored.append(RankedPosting(
            posting_id=int(row.id), title=row.title, company=row.company_name,
            score=score,
            why=f"{why} · role: {role_reason}" if role == "out_of_field" else why,
            verdict=verdicts.get(int(row.id)),
            role=role, role_reason=role_reason,
            zero_signal=zero_signal, zero_signal_reason=zero_signal_reason,
            unread_entry=unread_entry_title(
                role, row.title, entry_tier, declared_field(role_taxonomy)
            ),
            band=band, band_reason=band_reason,
            hard_filter=veto.clause if veto is not None else None,
            hard_filter_reason=veto.detail if veto is not None else "",
            age=age_band(row.first_seen_at, row.posted_at, now, new_days=SLATE_NEW_DAYS),
        ))
    # Score alone used to be the whole key, so a decided lead could rank below one nobody
    # has judged yet. Tier first, score second (D-477): tier 1 is a DECIDED `eligible` — the
    # deterministic verdict on the row, or a persisted final-gate `eligible` read the same
    # way the ineligible hide below reads `gate_verdicts` — AND role `in_field`; tier 2 is
    # `uncertain` + role `in_field`; tier 3 is everything else still visible (any-verdict
    # non-swe or no-role-signal, unevaluated, ...). Role is a term of tier 1 since run 5
    # (2026-09-05, D-483): without it every `eligible` posting whose title carried no role
    # signal at all — park rangers, pulmonologists, wealth associates, all `eligible` because
    # the body flagged nothing — outranked every undecided software lead, 20 of 30 delivered,
    # worsening each run as `built` retired the software ones. The release population is
    # role `in_field` in BOTH decided tiers. Score still orders WITHIN a tier — this re-orders
    # tiers, it does not re-weigh the score.
    #
    # Tier 0 sits above all three, for a profile targeting `entry`: an `in_field` title that
    # says it is entry-level in so many words (the field tier's `entry_markers` — "New Grad",
    # "Early Career", "Engineer I"). Measured 2026-09-26 on the live store: 664 open software
    # postings with such a title cleared every filter and ranked, for the "new grad" / "early
    # career" subset, at a median of ~2,955 behind a 40-lead slate, so the roles written for
    # exactly this user were the ones the slate never reached. Tiering only re-orders: every
    # hide below still applies to a tier-0 posting.
    #
    # A JD BODY that says so joins tier 0 the same way (the tier's `entry_body_markers` — "0-2
    # years", "new grad", "early career"): of 3,481 visible `in_field` postings with no title
    # marker on 2026-09-26, ~150 did, 126 of them ranked beyond 150; 37 of a 40-posting sample
    # were truly entry-level.
    # The body is the current version's, read only for an `in_field` row whose title carried no
    # marker, and never held: loading every open body here peaked the run at 11.9 GB. A title
    # naming one of the tier's `entry_marker_vetoes` ("intern", "co-op") earns tier 0 through no
    # marker: an internship is not a new-grad role.
    entry_body_marked = (
        _entry_body_marked(engine, scored, version_ids, entry_tier)
        if entry_tier is not None else set()
    )

    def _rank_tier(posting: RankedPosting) -> int:
        return rank_tier(
            role=posting.role,
            title=posting.title,
            decided_eligible=(
                posting.verdict == "eligible"
                or gate_verdicts.get(posting.posting_id) == "eligible"
            ),
            uncertain=posting.verdict == "uncertain",
            entry_tier=entry_tier,
            entry_body_marked=posting.posting_id in entry_body_marked,
            unread_entry_cleared=posting.unread_entry and cut_group(
                gate_verdicts.get(posting.posting_id), gate_seniority.get(posting.posting_id)
            ) != REST,
        )

    scored = [
        replace(
            r,
            tier=_rank_tier(r),
            judged=(
                judged_group(gate_verdicts.get(r.posting_id), gate_seniority.get(r.posting_id))
                if judged_first else OPEN
            ),
        )
        for r in scored
    ]
    scored = [replace(r, part=slate_part(r.tier, r.judged, r.age)) for r in scored]
    sponsor_index = _active_sponsor_index(settings, facts, output_console)
    if sponsor_index is None:
        scored.sort(key=lambda r: (r.part, r.tier, r.judged, -r.score.total))
    else:
        # A near-tie-break, never a verdict: `Score.total` is a float on [0, 1], so an exact tie
        # almost never fires and the 0.01 band (`round(total, 2)`) is what makes a tie exist. A
        # lookup miss ranks with an absent record: no record is not "does not sponsor".
        seen = {r.posting_id: sponsor_index.lookup(r.company) is not None for r in scored}
        scored.sort(
            key=lambda r: (
                r.part, r.tier, r.judged, -round(r.score.total, 2),
                0 if seen[r.posting_id] else 1, -r.score.total,
            )
        )
        output_console.print(
            f"sponsor history tie-break: {sum(seen[r.posting_id] for r in scored[:limit])} of "
            f"the first {limit} positions carry an H-1B filer flag"
        )
    # Hide persisted-ineligible postings BEFORE the limit, so `top N` returns up to N shown
    # rows instead of losing an eligible posting that ranks just below an ineligible one. An
    # unevaluated posting (verdict None) is never hidden (D-P2-10). The hidden count spans the
    # whole shortlist, not just the top N, so the user sees how many the filter removed.
    visible: list[RankedPosting] = []
    hidden = 0
    hidden_below_cutoff = 0
    below_cutoff_in_field: list[tuple[int, int]] = []
    below_cutoff_unread_entry: list[tuple[int, int]] = []
    below_cutoff_cleared: list[RankedPosting] = []
    hidden_duplicate = 0
    # Dedup runs last, over the post-eligibility population (design §1.4): the survivor is
    # elected among postings that would otherwise have been visible, so a group can never be
    # annihilated by electing a survivor an upstream filter had already hidden.
    eligible: list[RankedPosting] = []
    # T514: the postings on an employer's own board, and the requisitions this hide takes from one.
    board_ids = {int(row.id) for row in rows if row.provider in PROVIDER_NAMES}
    barred: set[tuple[str, str, str]] = set()
    for posting in scored:
        if not include_ineligible and (
            posting.verdict == "ineligible"
            or gate_verdicts.get(posting.posting_id) == "ineligible"
        ):
            hidden += 1
            # A `--fresh-hours` window cannot see every board posting, so it bars nothing.
            if first_seen_since is None and posting.posting_id in board_ids:
                key = posting_requisition_key(*posting_urls[posting.posting_id])
                if key is not None:
                    barred.add(key)
            continue
        eligible.append(posting)
    # T514: an aggregator's text can leave out the bar the employer's full ad states, so a lane copy
    # of a barred requisition is held beside the requisition-twin rule below. One open board posting
    # of it that reads otherwise releases it, whether or not that posting ranks. A copy delivered
    # before is not held. So no board posting is ever held here: one still in `eligible` has just
    # taken its key out of `barred`.
    barred_copies: set[int] = set()
    if barred:
        barred.difference_update(
            posting_requisition_key(row.url, row.employer_url, row.verified_url)
            for row in rows
            if int(row.id) in board_ids
            and verdicts.get(int(row.id)) != "ineligible"
            and gate_verdicts.get(int(row.id)) != "ineligible"
        )
        barred_copies = {
            p.posting_id for p in eligible
            if p.posting_id not in requisition_delivered
            and posting_requisition_key(*posting_urls[p.posting_id]) in barred
        }

    # After the ineligible hide, so a hidden row takes no reserved position. Reorders WITHIN each
    # tier only; every filter, counter and refill below is untouched. `postings.url` is the link
    # the queue page routes by; `employer_url` is only requisition-twin evidence.
    direct_routes: ApplyRoutes | None = None
    direct_share = DirectShareTally.off(settings.slate_direct_share)
    if settings.slate_direct_share > 0:
        routes = load_apply_routes(settings.config_dir)
        if routes.configured:
            direct_routes = routes
            direct_ids = frozenset(
                r.posting_id for r in eligible
                if routes.is_direct_auto(application_urls[r.posting_id])
            )
            reserved: dict[int, int] = {}
            reordered = interleave_direct(
                eligible,
                lambda r: r.posting_id in direct_ids,
                settings.slate_direct_share,
                reserved=reserved,
            )
            direct_share = DirectShareTally.measured(
                settings.slate_direct_share,
                leads=((r.posting_id, r.tier) for r in eligible),
                direct_ids=direct_ids,
                reserved=reserved,
            )
            moved = sum(a is not b for a, b in zip(eligible, reordered, strict=True))
            output_console.print(
                f"slate_direct_share {settings.slate_direct_share:g}: {moved} of {len(eligible)} "
                "positions moved",
                markup=False,
            )
            eligible = reordered
        else:
            inert_reason = routes.problem or "no apply-routes.toml in the config directory"
            direct_share = DirectShareTally.inert(settings.slate_direct_share, inert_reason)
            output_console.print(
                f"slate_direct_share {settings.slate_direct_share:g} is inert: " + inert_reason,
                markup=False,
            )
    # After the share, on the list it produced: leads on a `last_hosts` host go after every other
    # lead of their tier and judged group, so a board the owner fills one job at a time never takes
    # the place of a direct lead that is as good (D-716, T468). The file is read once when the share
    # already read it.
    last_routes = direct_routes or load_apply_routes(settings.config_dir)
    last_ids = frozenset(
        r.posting_id for r in eligible if last_routes.is_last(application_urls[r.posting_id])
    )
    if last_ids:
        reordered = move_last(eligible, lambda r: r.posting_id in last_ids)
        moved = sum(a is not b for a, b in zip(eligible, reordered, strict=True))
        output_console.print(
            f"last_hosts: {len(last_ids)} lead(s) last in their group, {moved} of {len(eligible)} "
            "positions moved",
            markup=False,
        )
        eligible = reordered
    # `None` unless armed, so a run with the share off pays nothing at the drop sites below.
    trace = direct_share if direct_share.state == "measured" else None

    # A second connection, deliberately. The function's existing `with engine.connect()`
    # block closes at `new_ids = ...`, well before scoring; every later line here runs with
    # no connection open, so reusing that `conn` raises ResourceClosedError. And the data
    # this needs cannot be prefetched inside the first block, because it is keyed on
    # `eligible`, which does not exist until scoring and the eligibility filter have run.
    #
    # The completeness gate: a partial backfill suppresses nothing. Not because partial
    # coverage is unsafe (an uncovered posting joins no group and is never suppressed) but
    # because survivor election over a subset is backfill-order-dependent, and Gate P6 has
    # to re-derive 20 sampled suppressions from the data.
    suppressions: dict[int, Suppression] = {}
    anchors: dict[int, int] = {}
    handled: dict[int, LedgerRow] = {}
    eligible_ids = [p.posting_id for p in eligible]
    with engine.connect() as dedup_conn:
        shared_ad = shared_ad_posting_ids(dedup_conn, eligible_ids)
        dormant = dormant_board_posting_ids(
            dedup_conn, eligible_ids, days=settings.dormant_board_days, now=now
        )
        # The run-scoped twins' membership test (B5). Empty when there is no run — `top`/gate
        # callers pass none and get zeros, matching every other run-scoped counter.
        judged_this_run: set[int] = (
            posting_ids_judged_this_run(
                dedup_conn,
                # A profile row was required to reach here (the NoProfileError check above),
                # so `run_eligibility` always returns a real identity when a run is present.
                profile_hash=cast(str, stats.profile_hash),
                rules_hash=cast(str, stats.rules_hash),
                engine_kind=ENGINE_KIND,
                engine_version=engine_version(),
                run_id=run_id,
            )
            if run_id is not None
            else set()
        )
        # Completeness is evaluated over ALL open postings, not just the eligible ones — it
        # is a property of the backfill, not of this query.
        ids_complete = identities_complete(dedup_conn)
        # The ledger (P6 slice 2 §5.1). Read in the same connection but OUTSIDE the completeness
        # gate below: a stored disposition records a decision this program already made, so it
        # governs whether or not dedup happens to be running this minute.
        anchors = job_anchors(dedup_conn, eligible_ids)
        owner_held = owner_holds(dedup_conn)
        handled = live_dispositions(
            dedup_conn, now=now, job_ids=sorted(set(anchors.values()))
        )
        if ids_complete:
            # What `identities regroup` counts as given. An application of any status is among the
            # protected jobs, and skips, reports and owner holds are among the queue actions.
            given_jobs = {
                *handled, *protected_job_ids(dedup_conn), *queue_action_job_ids(dedup_conn)
            }
            identities = load_identities(dedup_conn, eligible_ids)
            # Bounded by eligible_ids on purpose: body_text is the largest column in the
            # schema, and the unfiltered call would pull every open posting's body into
            # memory to deduplicate a few thousand leads.
            inputs_by_id = {
                row.posting_id: row for row in load_identity_inputs(dedup_conn, eligible_ids)
            }
            suppressions = {
                s.posting_id: s
                for s in resolve_duplicates(
                    # A held job (T452, shared ad) is no survivor: electing it would hide its copy
                    # as well.
                    [
                        inputs_by_id[i]
                        for i in eligible_ids
                        if i in inputs_by_id and i not in dormant and i not in shared_ad
                    ],
                    identities,
                    given=frozenset(pid for pid, job in anchors.items() if job in given_jobs),
                )
            }
        # Applied state (P6 item 5). Read alongside the ledger and keyed the same way, but from
        # a different table on purpose: an application is the operator's own record, written by
        # `track`, and mirroring it into a disposition would give one fact two homes that can
        # disagree. The ranker asks `applications` directly, exactly as `protected_job_ids`
        # already does for regrouping.
        # Read once, above, alongside the standing slate seed: two reads on SQLite are two
        # snapshots, and the seed and the suppression must agree about the same run.

    # Only non-duplicate rows are counted against `limit`. Drained duplicates are appended
    # unconditionally, so `--include-duplicates` can return more than `limit` rows.
    # Deliberate: a drain bounded by the rank cutoff reaches only the suppressed rows that
    # would also have ranked, which is not a re-entry path for the bucket — and the bucket is
    # what has to be auditable (a suppression that cannot be listed is a leak, not a filter).
    # The reconciliation identity still holds in both modes: with the drain open every
    # eligible posting lands in `visible` or `hidden_below_cutoff`; with it closed,
    # duplicates land in `hidden_duplicate` instead.
    kept = 0
    hidden_lane_copy_held = 0
    hidden_requisition_twin = 0
    hidden_application_limit = 0
    hidden_shared_ad = 0
    hidden_dormant_board = 0
    slate_limits = SlateLimits(engine, settings, now=now)
    if slate_limits.problem is not None:
        output_console.print(
            f"employer-groups.yaml is unusable: {slate_limits.problem}. Application limits are "
            "counted for each company on its own.",
            markup=False,
        )
    # requisition key -> the posting_ids holding it: the delivered and applied ones from the seed,
    # then every row this run delivers (D-654).
    requisition_held_by: dict[tuple[str, str, str], list[int]] = {}
    for holder, holder_url in requisition_urls.items():
        holder_key = posting_requisition_key(*holder_url)
        if holder_key is not None:
            requisition_held_by.setdefault(holder_key, []).append(holder)
    hidden_slate_cap = 0
    hidden_slate_cap_standing = 0
    hidden_cluster_cap = 0
    # `(company_id, normalized_title, content_hash)` -> the posting_ids holding slots for it, in
    # slate order.
    #
    # **SEEDED FROM THE STANDING QUEUE, not empty (D-439).** It was scoped to one call, and the
    # comment here said so: "the cap is per RUN and carries nothing forward". That was the defect.
    # D-345's cap DEFERS rather than drops — a capped row is never recorded `seen`, so it ranks
    # again on the very next run — so a group sharing one byte-identical JD delivered one member
    # per run, forever, and they piled up in a queue that does carry forward. Measured: 49 exact-key
    # groups holding 84 redundant standing leads, one group delivering on six consecutive runs.
    # Every one of those runs respected the cap.
    #
    # Seeding it makes the deferral end at the right moment instead of after one day: a second copy
    # of a byte-identical JD becomes useful exactly when the owner has actioned the first, and
    # `applied`/`skipped` are what say so. The re-entry path is unchanged in kind and strictly
    # better in timing — still no `seen` written, still no identity claim, still not D-295.
    slate_held_by: dict[tuple[int, str, str], list[int]] = {
        key: list(posting_ids) for key, posting_ids in standing_slate.items()
    }
    # The seed's members, flattened, so a capped row can say WHICH deferral it is waiting on.
    # Read only for reporting; `slate_held_by` grows as this run delivers, and membership here
    # does not, which is the distinction being counted.
    standing_ids = {posting_id for ids in standing_slate.values() for posting_id in ids}
    # `(company_id, normalized_title, canonical locations)` -> the posting_ids holding slots for
    # it, in slate order. **Empty, not seeded from the standing queue (T73).** The exact-key cap
    # is seeded because at a cap of 1 an unseeded deferral lasts exactly one day and the group
    # delivers a byte-identical copy per run forever (D-439). At a cap of 2 the shape is
    # different: the two delivered members become `seen`, so the run that follows serves the
    # next two rather than the same ones, and a five-member cluster is spread over three slates
    # instead of taking five slots out of one. Seeding it would additionally hold the third
    # member until the owner actioned one of the first two, which is a QUEUE policy and a
    # separate change; scoping this to the slate is what the ticket asked for and keeps the
    # deferral's end condition unconditional.
    cluster_held_by: dict[tuple[int, str, str], list[int]] = {}
    hidden_handled = 0
    hidden_applied = 0
    hidden_handled_this_run = 0
    hidden_applied_this_run = 0
    hidden_duplicate_this_run = 0
    surfaced_job_ids: list[int] = []
    # posting_id -> the job id appended to `surfaced_job_ids` for it.
    surfaced_job_of: dict[int, int] = {}
    for posting in eligible:
        suppression = suppressions.get(posting.posting_id)
        if suppression is not None and not include_duplicates:
            hidden_duplicate += 1
            if trace is not None:
                trace.drop("hidden_duplicate", posting.tier, posting.posting_id)
            if posting.posting_id in judged_this_run:
                hidden_duplicate_this_run += 1
            continue
        if suppression is not None:
            visible.append(replace(posting, duplicate_of=suppression.survivor_posting_id))
            continue
        # The ledger check sits after dedup and before the cutoff. Before the cutoff for the same
        # reason eligibility is: `top 8` should return 8 ACTIONABLE rows, not 8 slots of which
        # five were built last week.
        job_id = anchors.get(posting.posting_id)
        # Explicit owner intent earns no disposition and is never bypassed by inspection flags.
        if job_id in owner_held:
            hidden_handled += 1
            if trace is not None:
                trace.drop("hidden_handled", posting.tier, posting.posting_id)
            if posting.posting_id in judged_this_run:
                hidden_handled_this_run += 1
            continue
        # Applied state is checked BEFORE the ledger, so a job that is both applied-to and
        # `built` reports the applied reason. Not cosmetic: the ledger's `built` lapses on a
        # policy change and its drain would release the row, whereas an application never
        # should. Attributing the drop to the bucket that outlives the other keeps the count
        # honest for anyone reading the funnel to decide what to drain.
        applied_status = applied.get(job_id) if job_id is not None else None
        if applied_status is not None and not include_applied:
            hidden_applied += 1
            if trace is not None:
                trace.drop("hidden_applied", posting.tier, posting.posting_id)
            if posting.posting_id in judged_this_run:
                hidden_applied_this_run += 1
            continue
        if applied_status is not None:
            visible.append(replace(posting, applied_as=applied_status))
            continue
        disposition = handled.get(job_id) if job_id is not None else None
        if disposition is not None and not include_handled:
            hidden_handled += 1
            if trace is not None:
                trace.drop("hidden_handled", posting.tier, posting.posting_id)
            if posting.posting_id in judged_this_run:
                hidden_handled_this_run += 1
            continue
        if disposition is not None:
            visible.append(replace(posting, handled_as=disposition.disposition))
            continue
        if posting.hard_filter is not None:
            # Unbounded by ruling, and it `continue`s BEFORE `surfaced_job_ids` for the same
            # reason the duplicate drain does: looking into a quarantine must not record `seen`,
            # or the drain closes behind you (D-110). Not counted against `limit` either -- a
            # drain bounded by the cutoff reaches only the vetoed rows that would also have
            # ranked, which cannot audit the 59% of the corpus that never gets near it.
            visible.append(posting)
            continue
        if posting.posting_id in held_lane_copies:
            # A lane copy held by a STANDING board copy or a DELIVERED twin. Neither depends on
            # what else ranks this run, so it is dropped here, before `kept`, instead of taking a
            # slot and being dropped after the cutoff with nothing refilling it. Lane postings
            # never close (D-314), so a delivered-twin hold lasts indefinitely: left inside the
            # cutoff, 121 of the 150 ranked slots were held copies by run 686. No `seen` is
            # written, so the drain is the one `_suppress_lane_copies` states.
            hidden_lane_copy_held += 1
            if trace is not None:
                trace.drop("hidden_lane_copy", posting.tier, posting.posting_id)
            continue
        if posting.posting_id in shared_ad:
            # Before `kept` for the lane copies' reason above, and ahead of the dormant board
            # because a likely fake employer is the stronger claim.
            hidden_shared_ad += 1
            if trace is not None:
                trace.drop("hidden_shared_ad", posting.tier, posting.posting_id)
            continue
        if posting.posting_id in dormant:
            # T452. Before `kept` for the lane copies' reason above: it depends on nothing else that
            # ranks, so inside the cutoff it would take a slot, and a judge call, every night.
            hidden_dormant_board += 1
            if trace is not None:
                trace.drop("hidden_dormant_board", posting.tier, posting.posting_id)
            continue
        if kept < limit:
            # The requisition-twin rule (D-654): the same employer requisition as a posting that
            # was delivered or applied to, or as one already on this slate. Inside `kept < limit`
            # for the slate cap's attribution reason below, and ahead of it because it is the
            # stronger claim: one requisition, not one JD. Not surfaced and not counted against
            # `limit`, so the slot refills; no `seen` is written, so the row ranks again once its
            # holder closes or is reported. A row that was itself delivered is never held.
            # `barred_copies` (T514, above) is held here too: the requisition is answered for.
            url = posting_urls.get(posting.posting_id)
            requisition = posting_requisition_key(*url) if url is not None else None
            if posting.posting_id in barred_copies or (
                requisition is not None
                and posting.posting_id not in requisition_delivered
                and any(
                    held != posting.posting_id
                    for held in requisition_held_by.get(requisition, [])
                )
            ):
                hidden_requisition_twin += 1
                if trace is not None:
                    trace.drop("hidden_requisition_twin", posting.tier, posting.posting_id)
                continue
            # The slate cap (D-345), and it sits HERE rather than earlier for two reasons.
            # Inside `kept < limit`, so a row the rank cutoff would have dropped anyway is
            # attributed to `hidden_below_cutoff` — the constraint that actually bound first —
            # instead of being blamed on a cap that never decided anything. And after every
            # quarantine `continue` above, so a capped row is by construction one that cleared
            # all of them.
            slate_key = slate_keys.get(posting.posting_id)
            # A posting never caps ITSELF. The seed carries standing posting ids, and a standing
            # lead that is still rankable — one whose `seen` has aged out, or that was delivered
            # without a disposition — would otherwise find its own id in `holders` and defer
            # forever. Excluding it costs nothing within a run, where an id appears at most once.
            holders: list[int] = (
                [
                    held
                    for held in slate_held_by.get(slate_key, [])
                    if held != posting.posting_id
                ]
                if slate_key is not None
                else []
            )
            if len(holders) >= SLATE_CAP_PER_KEY and not include_slate_cap:
                # NOT surfaced and NOT counted against `limit`: the slot is refilled from
                # further down the ranking, and because no `seen` is recorded this row ranks
                # again. **The re-entry path is no longer "the next run" (D-439):** the blocker
                # may be a standing lead, and the deferral then ends when the owner applies to or
                # skips it — which is when a second copy of a byte-identical JD becomes useful.
                # A lead that can never be actioned is excluded from the seed for exactly this
                # reason (`standing_slate_keys`), so the deferral always has an end.
                hidden_slate_cap += 1
                if trace is not None:
                    trace.drop("hidden_slate_cap", posting.tier, posting.posting_id)
                if any(held in standing_ids for held in holders):
                    hidden_slate_cap_standing += 1
                continue
            if len(holders) >= SLATE_CAP_PER_KEY:
                # Annotated with the FIRST holder, and the seed is ordered so that means the
                # MOST RECENTLY DELIVERED one (`standing_slate_keys`). This renders to the
                # operator as "same JD as <id>", so the id has to be one they can place; naming
                # whichever copy carries the lowest posting id could point at a lead delivered a
                # month ago. Multi-holder keys are the ordinary case and the count grows until
                # this ships — 49 groups at D-439, 53 a day later.
                visible.append(replace(posting, slate_capped_by=holders[0]))
                continue
            # The CLUSTER cap (T73), and it sits HERE — inside `kept < limit` and immediately
            # AFTER the exact-key cap — for two reasons, both of them attribution. Inside the
            # cutoff, so a row the rank cutoff would have dropped anyway is counted as
            # `hidden_below_cutoff` and not blamed on a cap that decided nothing. After the
            # exact-key cap, so a row whose JD is byte-identical to a lead already in front of
            # the owner is reported as that stronger claim; this bucket then means only "the
            # same role at the same place, already twice on this slate", which is what the
            # reader has to act on differently.
            cluster_key = cluster_keys.get(posting.posting_id)
            # A posting never caps ITSELF, for the reason the exact-key cap does not: within a
            # run an id appears at most once, so this costs nothing here, and it keeps the two
            # branches reading the same way rather than relying on the seed being empty.
            cluster_holders: list[int] = (
                [
                    held
                    for held in cluster_held_by.get(cluster_key, [])
                    if held != posting.posting_id
                ]
                if cluster_key is not None
                else []
            )
            if len(cluster_holders) >= CLUSTER_CAP_PER_KEY and not include_cluster_cap:
                # NOT surfaced and NOT counted against `limit`: the slot refills from further
                # down the ranking, and because no `seen` is recorded this row ranks again on
                # the next run. A DEFERRAL, never a suppression — nothing is dropped and no
                # claim is made that these postings are one job.
                hidden_cluster_cap += 1
                if trace is not None:
                    trace.drop("hidden_cluster_cap", posting.tier, posting.posting_id)
                continue
            if len(cluster_holders) >= CLUSTER_CAP_PER_KEY:
                visible.append(replace(posting, cluster_capped_by=cluster_holders[0]))
                continue
            # T451. Last of the holds: it reads the body, and it takes one of the employer's places
            # for the lead it admits, which must be a lead every cap above let through.
            if not slate_limits.admit(
                version_ids.get(posting.posting_id), job_id, posting.company
            ):
                hidden_application_limit += 1
                if trace is not None:
                    trace.drop("hidden_application_limit", posting.tier, posting.posting_id)
                continue
            # A drained row is NOT surfaced. `--include-over-seniority`, `--include-non-swe` and
            # `--include-zero-signal` let you inspect a quarantine; recording those rows `seen`
            # would make looking into the bucket suppress them from later runs, so the drain
            # would close behind you. Every drain has to be a re-entry path, not a one-way
            # consumption of the queue (CLAUDE.md). The duplicate/applied/handled drains already
            # `continue` above this line and so were never affected; these three reach it
            # because their rows are ordinary members of `eligible`.
            if (
                job_id is not None
                and posting.band != "above_band"
                and posting.role != "out_of_field"
                and posting.zero_signal != "veto"
            ):
                surfaced_job_ids.append(job_id)
                # The reverse link `RankedPosting` does not carry. `_suppress_lane_copies`
                # runs after this loop and has to take a dropped row back OUT of
                # `surfaced_job_ids`, or the row is written `seen` and never re-enters.
                surfaced_job_of[posting.posting_id] = job_id
            if slate_key is not None:
                # `not in` guards the seed: a standing lead that is still rankable is
                # self-excluded above and then delivered, and appending it again would make
                # `len(holders)` stop counting DISTINCT holders. Harmless at a cap of 1 and
                # silently halving the allowance at any higher value.
                holding = slate_held_by.setdefault(slate_key, [])
                if posting.posting_id not in holding:
                    holding.append(posting.posting_id)
            if cluster_key is not None:
                # `not in` for the reason the slate registration needs it: at a cap above 1,
                # appending an id twice would make `len(cluster_holders)` stop counting DISTINCT
                # holders and silently halve the allowance. Unreachable within one run, and
                # cheap enough that the invariant is stated rather than assumed.
                cluster_holding = cluster_held_by.setdefault(cluster_key, [])
                if posting.posting_id not in cluster_holding:
                    cluster_holding.append(posting.posting_id)
            if requisition is not None:
                requisition_holding = requisition_held_by.setdefault(requisition, [])
                if posting.posting_id not in requisition_holding:
                    requisition_holding.append(posting.posting_id)
            visible.append(posting)
            kept += 1
        else:
            # Counted, not discarded. Everything here cleared every filter and was beaten
            # only by rank, which is a different reason from every other bucket and the one
            # the funnel could not name before P0 item 3.
            hidden_below_cutoff += 1
            if trace is not None:
                trace.drop("capped_by_top_n", posting.tier, posting.posting_id)
            if (
                posting.tier <= 1
                and posting.judged == IN_BAND
                and posting.posting_id not in barred_copies
            ):
                # The holds above, read for a list that takes no slot: a copy of a delivered lead,
                # or of one already in this list, is no job that waits (T489). Past the cutoff no
                # lead is admitted again, so adding to the holders moves nothing above.
                url = posting_urls.get(posting.posting_id)
                copies: list[tuple[list[int], int]] = []
                if url is not None and (requisition := posting_requisition_key(*url)) is not None:
                    copies.append((requisition_held_by.setdefault(requisition, []), 1))
                if (slate_key := slate_keys.get(posting.posting_id)) is not None:
                    copies.append((slate_held_by.setdefault(slate_key, []), SLATE_CAP_PER_KEY))
                if (cluster_key := cluster_keys.get(posting.posting_id)) is not None:
                    copies.append(
                        (cluster_held_by.setdefault(cluster_key, []), CLUSTER_CAP_PER_KEY)
                    )
                # The employer's application limit holds here too (T511): a run fills places from
                # this list, and a job over the limit is no job that waits. Asked after the copies,
                # because an admitted job takes one of the employer's places.
                if all(
                    sum(h != posting.posting_id for h in ids) < cap for ids, cap in copies
                ) and slate_limits.admit(
                    version_ids.get(posting.posting_id), job_id, posting.company
                ):
                    for ids, _cap in copies:
                        ids.append(posting.posting_id)
                    below_cutoff_cleared.append(posting)
            version_id = version_ids.get(posting.posting_id)
            if version_id is None:
                continue
            if posting.role == "in_field":
                below_cutoff_in_field.append((posting.posting_id, version_id))
            elif posting.unread_entry:
                below_cutoff_unread_entry.append((posting.posting_id, version_id))
    # D-498 rule (a), and it sits HERE rather than inside the fill loop because the rule is not a
    # cap. A cap asks "has this key had its allowance?", which accumulates in slate order; this
    # asks "is the EMPLOYER's own copy of this job in front of the owner?", and on a slate ordered
    # by rank the board copy can sit below the lane copy. Deciding it after the loop is what makes
    # the answer independent of which copy happened to rank higher. It also costs one query over
    # at most `limit` ids instead of a `cross_host` key for every one of the ~178k candidates the
    # loop never surfaces.
    #
    # **Before `_record_surfaced`, and that is load-bearing.** A dropped row must not be written
    # `seen`, or the deferral would not re-enter on the run after the board copy is actioned and
    # the drain would close behind the operator (the rule the block comment above states).
    visible_before_lane_copy = visible
    visible, hidden_lane_copy, lane_copy_ids = _suppress_lane_copies(
        engine,
        visible,
        standing_board_keys=standing_board_keys,
        delivered_keys=delivered_keys,
        delivered_ids=delivered_ids,
        include_lane_copy=include_lane_copy,
    )
    hidden_lane_copy += hidden_lane_copy_held
    if below_cutoff_cleared:
        # The same rule over the slate and the waiting jobs together; the slate is settled above.
        _, _, waiting_copies = _suppress_lane_copies(
            engine,
            [*visible, *below_cutoff_cleared],
            standing_board_keys=standing_board_keys,
            delivered_keys=delivered_keys,
            delivered_ids=delivered_ids,
            include_lane_copy=False,
        )
        below_cutoff_cleared = [
            p for p in below_cutoff_cleared if p.posting_id not in waiting_copies
        ]
    if trace is not None:
        for dropped in visible_before_lane_copy:
            if dropped.posting_id in lane_copy_ids:
                trace.drop("hidden_lane_copy", dropped.tier, dropped.posting_id)
        trace.finish((r.posting_id, r.tier) for r in visible)
    lane_copy_job_ids = {
        surfaced_job_of[posting_id]
        for posting_id in lane_copy_ids
        if posting_id in surfaced_job_of
    }
    surfaced_job_ids = [j for j in surfaced_job_ids if j not in lane_copy_job_ids]
    if record_surfaced:
        _record_surfaced(engine, settings, surfaced_job_ids, now=now, run_id=run_id)
    # Start/completion only: the ranker has several filtering passes, not one row loop.
    progress.advance(len(rows))
    progress.finish()
    if direct_routes is not None:
        # The delivered reading, not the target: rows dropped in the loop above can leave it short
        # of the setting, and the reserve has never been seen working until this line says so.
        direct_shown = sum(
            direct_routes.is_direct_auto(application_urls[r.posting_id]) for r in visible
        )
        output_console.print(
            f"slate_direct_share {settings.slate_direct_share:g}: {direct_shown} direct of "
            f"{len(visible)} on the ranked slate",
            markup=False,
        )
    return RankedResults(
        surfaced_job_ids=tuple(surfaced_job_ids),
        visible=visible,
        hidden_ineligible=hidden,
        hidden_non_swe=hidden_non_swe,
        hidden_zero_signal=hidden_zero_signal,
        signal_unmeasured=signal_unmeasured,
        role_unmeasured=role_unmeasured,
        hidden_over_seniority=hidden_over_seniority,
        uncertain_band=uncertain_band,
        band_tokens_seen_while_inert=band_tokens_seen_while_inert,
        considered=len(rows),
        hidden_hard_filter=hidden_hard_filter,
        hidden_below_cutoff=hidden_below_cutoff,
        below_cutoff_in_field=tuple(below_cutoff_in_field),
        below_cutoff_unread_entry=tuple(below_cutoff_unread_entry),
        below_cutoff_cleared=tuple(below_cutoff_cleared),
        skipped_not_new=skipped_not_new,
        hidden_duplicate=hidden_duplicate,
        hidden_slate_cap=hidden_slate_cap,
        hidden_slate_cap_standing=hidden_slate_cap_standing,
        hidden_cluster_cap=hidden_cluster_cap,
        hidden_lane_copy=hidden_lane_copy,
        hidden_requisition_twin=hidden_requisition_twin,
        hidden_application_limit=hidden_application_limit,
        hidden_shared_ad=hidden_shared_ad,
        hidden_dormant_board=hidden_dormant_board,
        identities_are_complete=ids_complete,
        hidden_handled=hidden_handled,
        hidden_applied=hidden_applied,
        judged_this_run_ids=frozenset(judged_this_run),
        hidden_handled_this_run=hidden_handled_this_run,
        hidden_applied_this_run=hidden_applied_this_run,
        hidden_duplicate_this_run=hidden_duplicate_this_run,
        suppressions=tuple(suppressions.values()),
        tenant_assumptions=tenant,
        direct_share=direct_share,
        direct_routes=direct_routes,
    )


def _suppress_lane_copies(
    engine: Engine,
    visible: list[RankedPosting],
    *,
    standing_board_keys: dict[str, tuple[int, ...]],
    delivered_keys: dict[str, tuple[int, ...]],
    delivered_ids: frozenset[int],
    include_lane_copy: bool,
) -> tuple[list[RankedPosting], int, set[int]]:
    """D-498 rules (a) and (b): drop a lane copy of a job this slate already carries.

    ONE claim, two ways of establishing it, and `lane_copy_of` is what tells them apart on a row.
    **Rule (a)** — the survivor is the EMPLOYER'S OWN board posting, on this slate or standing in
    the queue; the board's JD is canonical, so the aggregator's rendering of it is redundant.
    **Rule (b)** — no board member exists anywhere, and the survivor is the HIGHEST-RANKED LANE
    copy of the same job on this slate. That is the weaker claim: nothing points at the employer's
    own rendering, only at a copy the ranker already put in front of the owner.

    **Rule (c) is REFUSED and is not implemented here** (D-498): suppressing within ANY
    `cross_host` group would take Microsoft's four real Redmond requisitions, which are four
    EMPLOYER-BOARD rows — so no rule above can reach them, and that is by construction rather
    than by a guard.

    Returns the surviving slate, the drop count, and the POSTING ids dropped — the caller maps
    those back to job ids and keeps them out of `_record_surfaced`, because a row written `seen`
    would not re-enter after the board copy is actioned.

    **A board copy holds only if it is ON THIS SLATE or STANDING IN THE QUEUE.** Not "exists in
    the store": that would defer a lane copy behind a board row nobody is ever shown, and a
    quarantine whose release condition can never fire is a leak, not a filter. Both halves have a
    live end — a slate member is being delivered right now, and a standing member stops holding
    when it is applied to, skipped, reported or closed (`standing_board_cross_host_keys`).

    **The delivered-twin rule, between (a) and (b).** A lane copy that has NEVER been delivered is
    also dropped when any copy of its group — board or lane — was delivered in an earlier run and
    is still open and unreported, even if the owner applied to it or skipped it
    (`delivered_cross_host_keys`, which states the drain). Rule (b) alone could not see it: its
    survivor has to be on THIS slate, and a delivered lead does not rank again. A lane row that was
    itself delivered is never dropped by this arm, so two delivered copies cannot hold each other
    and both vanish.

    **It can never hide a board posting.** Only rows on a LANE company are ever dropped, under
    either rule.

    **Under rule (b) it can defer a lane row whose twin is a genuinely different requisition** --
    the residual rule (c) makes unacceptable at employer-board scale. It is bounded three ways:
    the survivor is always delivered, so the job is never hidden; no `seen` row is written, so the
    deferred copy ranks again on the very next run; and it reaches only groups where NO employer
    board covers the company at all, which is where two aggregators indexing one posting is far
    likelier than one employer running two identical openings only aggregators can see.

    **A twin proven different holds nothing** (`store/lane_twins.proven_different`): two copies in
    one group that state disjoint salaries or years bars are two openings.

    **A copy with no location joins by its text.** With no location on one side there is no
    `cross_host` key, so two lane rows with one company and one title are the same job when their
    bodies nearly coincide (`store/lane_twins.is_copy`). Lane rows only, on either side.

    **Last, a copy under another employer name joins by its text too** (D-802,
    `store/lane_twins.text_copies`): "HPE" on the board and "Hewlett Packard Enterprise | HPE" on a
    lane, or one insurer's ad under three of its brands. It is held by an employer-board posting on
    this slate, a higher-ranked lane copy on it, or, when never delivered itself, a delivered
    posting that is still open.
    """
    if not visible:
        return visible, 0, set()
    ids = [p.posting_id for p in visible]
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                posting_identities.c.posting_id,
                posting_identities.c.identity_key,
                companies.c.provider,
            )
            .join(postings, postings.c.id == posting_identities.c.posting_id)
            .join(companies, companies.c.id == postings.c.company_id)
            .where(
                posting_identities.c.kind == "cross_host",
                # The CURRENT generation only. Identity rows are written beside history — the
                # UNIQUE key includes the version — and `identities reap` is manual, so a retired
                # generation sits on disk indefinitely; reading one would defer a lane copy on
                # evidence the identity subsystem has withdrawn. No current key means no group,
                # and no group means no suppression: the fail-open direction for this rule.
                posting_identities.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
                posting_identities.c.posting_id.in_(ids),
            )
        ).all()
        lanes = lane_postings(conn, ids)
        key_of: dict[int, str] = {}
        board_on_slate: dict[str, list[int]] = {}
        lane_members: dict[str, list[int]] = {}
        for row in rows:
            posting_id, key = int(row.posting_id), str(row.identity_key)
            key_of[posting_id] = key
            # Which ROW a posting sits on, never the URL host: the job-apps lane writes the
            # employer's own apply URL, so `classify_host` reads a lane copy as `ats`.
            if str(row.provider) in PROVIDER_NAMES:
                board_on_slate.setdefault(key, []).append(posting_id)
            else:
                lane_members.setdefault(key, []).append(posting_id)
        twins: dict[int, tuple[int, ...]] = {}
        copies: dict[int, tuple[int, ...]] = {}
        for posting_id, lane in lanes.items():
            group = key_of.get(posting_id)
            if group is not None:
                twins[posting_id] = (
                    *board_on_slate.get(group, ()),
                    *standing_board_keys.get(group, ()),
                    *delivered_keys.get(group, ()),
                    *lane_members[group],
                )
            copies[posting_id] = tuple(
                other.posting_id
                for other in lanes.values()
                if other.key == lane.key
                and other.posting_id != posting_id
                and not (other.located and lane.located)
            )
        evidence = evidence_for(
            conn, {pid: (*twins.get(pid, ()), *copies[pid]) for pid in lanes}
        )
        # `delivered_ids` knows only the postings with a `cross_host` key, so a delivered one that
        # names no place is missing from it; two such copies would hold each other and both vanish.
        holding, delivered_open = delivered_open_posting_ids(conn)
        same_text = text_copies(conn, lanes, {*ids, *holding})
    boards_here = set(ids) - lanes.keys()
    kept: list[RankedPosting] = []
    dropped: set[int] = set()
    hidden = 0
    # The lane rows kept so far. `visible` is in rank order, so the first copy kept is the
    # highest-ranked one, with no sorting and no tie-break: rule (b)'s survivor is the copy the
    # ranker already chose to put in front of the owner.
    lane_kept: set[int] = set()
    for posting in visible:
        pid = posting.posting_id
        if pid not in lanes:
            kept.append(posting)
            continue
        group = key_of.get(pid)
        holders: list[int] = []
        if group is not None:
            # Rule (a), then the delivered-twin rule (a copy of this job already went out in an
            # earlier run; only for a row never delivered itself, so two delivered copies cannot
            # hold each other), then rule (b): a HIGHER-RANKED LANE copy already on this slate. A
            # weaker claim than rule (a) — nothing here can point at the employer's own rendering —
            # and `lane_copy_of` is what tells the two apart on a row.
            for candidates in (
                (*board_on_slate.get(group, ()), *standing_board_keys.get(group, ())),
                () if pid in delivered_ids else delivered_keys.get(group, ()),
                tuple(other for other in lane_members[group] if other in lane_kept),
            ):
                holders = [
                    held
                    for held in candidates
                    if held != pid and not proven_different(evidence[pid], evidence[held])
                ]
                if holders:
                    break
        if not holders:
            holders = [
                held
                for held in copies[pid]
                if held in lane_kept and is_copy(evidence[pid], evidence[held])
            ]
        if not holders:
            holders = [
                held
                for held in same_text.get(pid, ())
                if held in boards_here
                or held in lane_kept
                or (held in holding and pid not in delivered_open)
            ]
        if not holders:
            lane_kept.add(pid)
            kept.append(posting)
            continue
        if include_lane_copy:
            kept.append(replace(posting, lane_copy_of=holders[0]))
            continue
        hidden += 1
        dropped.add(pid)
    return kept, hidden, dropped


def _held_lane_copy_ids(
    conn: Connection,
    *,
    standing_board_keys: dict[str, tuple[int, ...]],
    delivered_keys: dict[str, tuple[int, ...]],
    delivered_ids: frozenset[int],
    only: int | None = None,
    among: ColumnElement[bool] | None = None,
) -> set[int]:
    """The LANE postings `_suppress_lane_copies` drops on its two slate-independent arms.

    Rule (a)'s standing half (an employer-board copy standing in the queue) and the delivered-twin
    rule read only the seeds, never the slate, so whether they hold a row is known before ranking.
    The slate-relative arms (a board copy or a higher-ranked lane copy on THIS slate) stay after
    the cutoff, where their answer is defined. Both exceptions stated there (a pair proven
    different, a copy with no location) apply here. Same membership test as there: which ROW a
    posting sits on, the CURRENT `algorithm_version`, and a delivered row is never held by its
    twins.

    Reached through the held KEYS, not the candidates: the `(kind, identity_key)` index answers
    "who else shares this key" for the few thousand delivered and standing groups, where keying
    every ranked candidate would read a `cross_host` row for most of the open corpus.

    `only` asks about one posting: its twins alone are compared, not every held copy's (T558).
    `among` then narrows the deliveries read here, as the caller narrowed its seeds.
    """
    keys = sorted(standing_board_keys.keys() | delivered_keys.keys())
    twins: dict[int, tuple[int, ...]] = {}
    for chunk in id_chunks(keys):
        rows = conn.execute(
            select(
                posting_identities.c.posting_id,
                posting_identities.c.identity_key,
                companies.c.provider,
            )
            .join(postings, postings.c.id == posting_identities.c.posting_id)
            .join(companies, companies.c.id == postings.c.company_id)
            .where(
                posting_identities.c.kind == "cross_host",
                posting_identities.c.algorithm_version == IDENTITY_ALGORITHM_VERSION,
                posting_identities.c.identity_key.in_(chunk),
            )
        ).all()
        for row in rows:
            posting_id, key = int(row.posting_id), str(row.identity_key)
            if str(row.provider) in PROVIDER_NAMES:
                continue
            holders = standing_board_keys.get(key, ())
            if posting_id not in delivered_ids:
                holders = (*holders, *delivered_keys.get(key, ()))
            if holders:
                twins[posting_id] = holders
    # A copy with no location on either side has no `cross_host` key to be reached through.
    holding, delivered = delivered_open_posting_ids(conn, among=among)
    copies = {
        posting_id: holders
        for posting_id, holders in open_copies(conn, lane_postings(conn, holding).values()).items()
        if posting_id not in delivered
    }
    if only is not None:
        twins = {pid: held for pid, held in twins.items() if pid == only}
        copies = {pid: held for pid, held in copies.items() if pid == only}
    evidence = evidence_for(
        conn, {pid: (*twins.get(pid, ()), *copies.get(pid, ())) for pid in {*twins, *copies}}
    )
    return {
        posting_id
        for posting_id, holders in twins.items()
        if any(not proven_different(evidence[posting_id], evidence[held]) for held in holders)
    } | {
        posting_id
        for posting_id, holders in copies.items()
        if any(is_copy(evidence[posting_id], evidence[held]) for held in holders)
    }


def is_held_lane_copy(conn: Connection, posting_id: int) -> bool:
    """Whether `_held_lane_copy_ids` holds this one open lane posting, read now (T573).

    The delivery barrier asks it of each lead up to three times. Building the ranker's whole-store
    seeds each time to look one posting up in them was most of the tailor stage, so whoever COULD
    hold the lead is found first, from its own keys. Most leads have nobody, and then no delivery
    is read. Otherwise the same rule is asked with its seeds narrowed to those few. Nothing is kept
    from one call to the next: the answer has to be the store's at that moment.
    """
    holders = possible_holders(conn, posting_id)
    if not holders:
        return False
    among = deliveries_of({posting_id, *holders})
    delivered_keys, delivered_ids = delivered_cross_host_keys(conn, among=among)
    return bool(
        _held_lane_copy_ids(
            conn,
            standing_board_keys=standing_board_cross_host_keys(
                conn, skipped=set(skipped_job_ids(conn)), among=among
            ),
            delivered_keys=delivered_keys,
            delivered_ids=delivered_ids,
            only=posting_id,
            among=among,
        )
    )


def _record_surfaced(
    engine: Engine,
    settings: Settings,
    job_ids: Sequence[int],
    *,
    now: datetime,
    run_id: int | None,
) -> None:
    """Mark the jobs this call surfaced as leads `seen`, TTL'd by `seen_ttl_days`.

    Written here rather than by each caller so `top` and the pipeline cannot drift on what counts
    as "surfaced". That makes the ranker a writer, which it already was — it calls
    `run_eligibility`, which persists verdicts.

    Monotonic, so this is a no-op against a job already `built` or `skipped`: `record_disposition`
    returns False without writing rather than downgrading it.

    **Not swallowed.** A failed `seen` write means tomorrow's run re-serves today's rows, which
    is the exact defect this slice exists to remove — measured live, five postings each tailored
    across four separate runs. Silently degrading back to that is worse than failing loudly.

    Consequence, deliberate and reversible: two `top --record` invocations inside the TTL show
    different rows, because the first advanced the queue. `--include-handled` brings them back,
    and the command says so whenever the bucket is non-empty.
    """
    if not job_ids:
        return
    expires_at = now + timedelta(days=settings.seen_ttl_days)
    with engine.begin() as conn:
        for job_id in job_ids:
            record_disposition(
                conn,
                job_id,
                disposition="seen",
                reason="surfaced",
                expires_at=expires_at,
                now=now,
                run_id=run_id,
            )


def count_filter_matches(engine: Engine, settings: Settings) -> int | None:
    """Count open postings that pass hard filters, or None if no profile."""
    version = load_taxonomy(settings.config_dir).version
    with engine.connect() as conn:
        profile_row = get_profile(conn)
        if profile_row is None:
            return None
        profile = profile_view_from_row(
            profile_row, load_entry_tier(settings.config_dir, profile_row)
        )
        rows = conn.execute(
            select(
                postings.c.title,
                postings.c.posted_at,
                postings.c.locations_json,
                postings.c.remote_policy,
                extractions.c.json.label("extraction_json"),
            )
            .outerjoin(
                extractions,
                (extractions.c.posting_id == postings.c.id)
                & (extractions.c.content_hash == postings.c.content_hash)
                & (extractions.c.kind == "taxonomy")
                & (extractions.c.engine_version == version),
            )
            .where(postings.c.status == "open")
        ).all()
    count = 0
    for row in rows:
        if passes_hard_filters(
            row.title,
            list(row.locations_json or []),
            row.remote_policy,
            profile,
            settings.location_filter_mode,
        ):
            count += 1
    return count


def _why_cell(posting: RankedPosting) -> str:
    """A drained row names why it was suppressed, inline, so it can never be read as an ordinary
    lead. Every drain annotates; a normally-visible row is unannotated."""
    # EVERY applicable drain annotates, not just the first one matched. A row can be drained
    # twice: `above_band` reaches `visible` only through `--include-over-seniority`, and a
    # duplicate/applied/handled row reaches it through its own `--include-*`. Returning on the
    # first match showed such a row as merely over-band, so the operator could not tell it was
    # also one they had already applied to — a suppression you cannot read is the leak this
    # column exists to close. The last three are mutually exclusive by construction (each
    # `continue`s in the ranker), and so are `hard_filter`, `slate_capped_by` and
    # `cluster_capped_by`: the hard-filter drain `continue`s before the rank cutoff, which is
    # where both caps fire, the two caps `continue` past each other, and the last three
    # `continue` before them too. So at most three annotations ever appear — one of
    # (hard filter, zero signal, over band), (zero signal, over band, slate cap) or
    # (zero signal, over band, cluster cap).
    # `uncertain` and `zero_signal == "unmeasured"` are deliberately NOT annotated: neither is
    # a drain, both are normally-visible rows, and an extraction outage would annotate the whole
    # table with a fact the notice already states once.
    notes: list[str] = []
    if posting.hard_filter is not None:
        notes.append(f"hard filter: {posting.hard_filter} ({posting.hard_filter_reason})")
    if posting.zero_signal == "veto":
        notes.append(posting.zero_signal_reason)
    if posting.band == "above_band":
        notes.append(posting.band_reason)
    if posting.slate_capped_by is not None:
        notes.append(f"slate cap: same JD as {posting.slate_capped_by}")
    if posting.cluster_capped_by is not None:
        notes.append(
            f"cluster cap: same company, title and location as {posting.cluster_capped_by}"
        )
    if posting.lane_copy_of is not None:
        notes.append(f"lane copy: the employer's own board posting is {posting.lane_copy_of}")
    if posting.duplicate_of is not None:
        notes.append(f"duplicate of {posting.duplicate_of}")
    elif posting.applied_as is not None:
        notes.append(f"already applied ({posting.applied_as})")
    elif posting.handled_as is not None:
        notes.append(f"already {posting.handled_as}")
    return " · ".join([posting.why, *notes])


def _verdict_token(verdict: str | None) -> str:
    """A one-token eligibility flag, chosen so no value reads as a clean bill of health
    (D-P2-18): `eligible` means only that no catalogued disqualifier was detected."""
    return {
        "ineligible": "blocked",
        "uncertain": "check",
        "eligible": "no flags",
    }.get(verdict or "", "-")


def _print_hidden_notices(
    target: Console,
    results: RankedResults,
    *,
    include_ineligible: bool,
    include_non_swe: bool,
    include_zero_signal: bool,
    include_over_seniority: bool,
    include_hard_filter: bool,
    include_duplicates: bool,
    include_slate_cap: bool,
    include_cluster_cap: bool,
    include_lane_copy: bool,
    include_handled: bool,
    include_applied: bool,
) -> None:
    """Name every bucket that removed rows, and its drain.

    Extracted so the empty-result path can print them too. It used to return before reaching
    them, which hid a bucket exactly when its notice was the *only* thing left to say: a run
    whose single eligible posting was already applied to printed "no open postings match your
    filters" — an assertion that the corpus is empty — and never mentioned the posting, the
    suppression, or `--include-applied`. A quarantine whose drain is unmentioned is a leak
    (CLAUDE.md). The JSON path had the opposite half of the same defect — it printed before its
    early return but named only the handled and applied buckets — so both paths call this now,
    and a bucket added here reaches both.
    """
    if results.hidden_ineligible and not include_ineligible:
        target.print(
            f'{results.hidden_ineligible} hidden as ineligible. "no flags" means no catalogued '
            "disqualifier was detected, not that you qualify.",
            markup=False,
        )
    if results.hidden_non_swe and not include_non_swe:
        target.print(
            f"{results.hidden_non_swe} hidden as non-software roles — see them with "
            "--include-non-swe, each with the title text that vetoed it.",
            markup=False,
        )
    if results.hidden_zero_signal and not include_zero_signal:
        target.print(
            f"{results.hidden_zero_signal} hidden as zero-signal — the title carried no role "
            "signal and the job description yielded no recognised requirement terms, or fewer "
            "than 3 under a title with no technical word. See them "
            "with --include-zero-signal, each naming what triggered it.",
            markup=False,
        )
    if results.signal_unmeasured:
        # Printed unconditionally, with no drain to offer, because these rows are ALREADY
        # visible — nothing is being withheld. It is the zero-signal rule's abstain rate: the
        # body was never read, so "no signal" is a claim it is not entitled to make. Non-zero
        # here means the gate is partly inert, which `hidden_zero_signal == 0` alone cannot say.
        target.print(
            f"{results.signal_unmeasured} title(s) with no role signal had no readable body, "
            "so the zero-signal rule could not fire and they were passed through unfiltered — "
            "`show <id>` names the cause per row: a missing taxonomy extraction clears on the "
            "next ranking command, an empty JD body means the board is serving stubs.",
            markup=False,
        )
    if results.role_unmeasured:
        # Printed unconditionally, like `signal_unmeasured`: these rows are already visible. It is
        # the role gate's abstain rate — with no role taxonomy nothing is classified at all.
        target.print(
            f"{results.role_unmeasured} title(s) were not role-classified: you have no role "
            "taxonomy (missing_profile_field:role_taxonomy). Run `boardwatch profile "
            "role-taxonomy` to set one.",
            markup=False,
        )
    if results.hidden_over_seniority and not include_over_seniority:
        target.print(
            f"{results.hidden_over_seniority} hidden as above your target seniority band — see "
            "them with --include-over-seniority, each with the title text that vetoed it.",
            markup=False,
        )
    if results.hidden_hard_filter and not include_hard_filter:
        # The largest bucket in the pipeline, and until now the only one with no drain to name.
        target.print(
            f"{results.hidden_hard_filter} hidden by hard filters (excluded title, or a "
            "non-US location/job-ad convention in hard mode) — see them with "
            "--include-hard-filter, each naming the clause and the text that vetoed it.",
            markup=False,
        )
    if results.band_tokens_seen_while_inert:
        # The gate is INERT, not absent. Reported rather than silent for the same reason an
        # abstain is: a rule that cannot fire is a monitoring failure, and an operator who
        # never learns the setting exists cannot choose to use it.
        target.print(
            f"seniority filtering is OFF — {results.band_tokens_seen_while_inert} title(s) "
            "carry a seniority signal that was not acted on. Set a target band with "
            "`boardwatch profile edit`.",
            markup=False,
        )
    if results.uncertain_band:
        # Printed unconditionally, with no drain to offer, because these rows are ALREADY
        # visible — nothing is being withheld. It is the abstain rate: a level token the gate
        # could not resolve, which is a gap in the bindings rather than a fact about the job.
        target.print(
            f"{results.uncertain_band} title(s) carry a level the seniority gate could not "
            "resolve, so they were passed through unfiltered — bind those companies to a "
            "scheme in leveling-bindings.yaml.",
            markup=False,
        )
    if results.hidden_slate_cap and not include_slate_cap:
        # The two deferrals are named separately because they end on different events, and
        # saying "apply to or skip the one you have" about a row blocked by THIS run's slate
        # would be wrong — that one returns tomorrow whatever the owner does.
        standing = results.hidden_slate_cap_standing
        waiting = (
            f" {standing} of them wait on a lead already in your queue and return when you "
            "apply to or skip it; the rest return on the next run."
            if standing
            else " They return on the next run."
        )
        target.print(
            f"{results.hidden_slate_cap} slot(s) freed by the slate cap — one lead per "
            f"company, title and byte-identical JD, counting the ones already in your queue."
            f"{waiting} Deferred, not dropped; see them with --include-slate-cap.",
            markup=False,
        )
    if results.hidden_cluster_cap and not include_cluster_cap:
        # Named apart from the slate cap because it makes a WEAKER claim and the operator acts
        # on it differently: nothing here says two postings are the same job, only that one
        # role at one place had already taken its two slots on this slate.
        target.print(
            f"{results.hidden_cluster_cap} slot(s) freed by the cluster cap — at most "
            f"{CLUSTER_CAP_PER_KEY} leads per company, title and location on one slate, so a "
            "single opening written several ways cannot take the day. They return on the next "
            "run; nothing is dropped and nothing is claimed to be a duplicate. See them with "
            "--include-cluster-cap.",
            markup=False,
        )
    if results.hidden_application_limit:
        # No flag drains it: the leads it waits on are on the queue page, and so is the way out.
        target.print(
            f"{results.hidden_application_limit} held because the job or your employer list "
            "says how many of that employer's jobs you may apply to, and your applications and "
            "waiting leads already use every place. They return when you skip one of those leads "
            "or a place comes free.",
            markup=False,
        )
    if results.hidden_shared_ad:
        target.print(
            f"{results.hidden_shared_ad} held as possible fake ads: the same text was posted under "
            "five or more company names. Do not send personal details.",
            markup=False,
        )
    if results.hidden_dormant_board:
        target.print(
            f"{results.hidden_dormant_board} held because the job is old and its board has posted "
            "nothing since. They return when the board posts again; `dormant_board_days` sets the "
            "age.",
            markup=False,
        )
    if results.hidden_lane_copy and not include_lane_copy:
        # A different claim again, and the operator acts on it differently: nothing was deferred
        # and nothing was called a duplicate — the employer's own posting for this job is already
        # in front of them, so an aggregator's rendering of it is not worth a second slot.
        target.print(
            f"{results.hidden_lane_copy} aggregator-lane cop(ies) removed because this slate "
            "already carries the same job — the employer's own board posting for it (on this "
            "slate or standing in the queue), or failing that a higher-ranked lane copy. No "
            "board posting is ever removed this way, and they return once the survivor is "
            "applied to, skipped or closed. See them with --include-lane-copy.",
            markup=False,
        )
    if results.hidden_duplicate and not include_duplicates:
        target.print(
            f"{results.hidden_duplicate} hidden as duplicates — see them with "
            "--include-duplicates, each naming the posting it duplicates.",
            markup=False,
        )
    if results.hidden_handled and not include_handled:
        # Printed because the queue advancing is otherwise indistinguishable from the corpus
        # shrinking: a job you were shown yesterday is simply absent today, with no visible
        # reason. `seen` rows lapse on their own; `built`/`skipped` need `ledger reopen`.
        target.print(
            f"{results.hidden_handled} hidden as already handled or owner-held; inspect decisions "
            "with --include-handled, or owner holds with `ledger holds`.",
            markup=False,
        )
    if results.hidden_applied and not include_applied:
        # Named separately from `hidden_handled` because the drain is different: this bucket is
        # not released by `ledger reopen` or by any TTL, only by `track status <id> withdrawn`.
        target.print(
            f"{results.hidden_applied} hidden as already applied to — see them with "
            "--include-applied, each naming its application status.",
            markup=False,
        )


def _new_posting_ids(conn: Connection) -> set[int]:
    """Posting ids with a `new` event past the digest cursor (D18).

    `new` only: a reopened or revised posting is in the digest but is not a new
    opportunity, and --new is documented as "postings with a `new` event after the
    digest cursor".
    """
    cursor = get_digest_cursor(conn)
    rows = conn.execute(
        select(posting_events.c.posting_id)
        .where(posting_events.c.id > cursor)
        .where(posting_events.c.kind == "new")
    ).all()
    return {int(row.posting_id) for row in rows}


def top(
    ctx: typer.Context,
    n: int = typer.Argument(10, help="Number of postings to show."),
    include_ineligible: bool = typer.Option(
        False, "--include-ineligible", help="Show postings persisted as ineligible."
    ),
    include_non_swe: bool = typer.Option(
        False, "--include-non-swe", help="Show postings the title role gate reads as non-software."
    ),
    include_zero_signal: bool = typer.Option(
        False,
        "--include-zero-signal",
        help="Show postings whose title carried no role signal and whose job description "
        "yielded no recognised requirement terms (fewer than 3 if the title has no technical "
        "word).",
    ),
    include_over_seniority: bool = typer.Option(
        False,
        "--include-over-seniority",
        help="Show postings whose title names a band above your target seniority band.",
    ),
    include_hard_filter: bool = typer.Option(
        False,
        "--include-hard-filter",
        help="Show postings vetoed by the hard filters, each naming the clause that did it.",
    ),
    include_duplicates: bool = typer.Option(
        False, "--include-duplicates", help="Show postings suppressed as duplicates."
    ),
    include_slate_cap: bool = typer.Option(
        False,
        "--include-slate-cap",
        help="Show leads the slate cap deferred (same company, title and JD as one you "
        "already have).",
    ),
    include_cluster_cap: bool = typer.Option(
        False,
        "--include-cluster-cap",
        help=f"Show leads the cluster cap deferred (more than {CLUSTER_CAP_PER_KEY} leads for "
        "one company, title and location on this slate).",
    ),
    include_lane_copy: bool = typer.Option(
        False,
        "--include-lane-copy",
        # The redundancy rule is D-498 rule (a).
        help="Show aggregator-lane leads removed because the employer's own board posting for "
        "the same job is already in front of you.",
    ),
    include_handled: bool = typer.Option(
        False,
        "--include-handled",
        help="Show postings already built, skipped, or surfaced inside their seen TTL.",
    ),
    include_applied: bool = typer.Option(
        False,
        "--include-applied",
        help="Show postings whose job you have already applied to.",
    ),
    new: bool = typer.Option(
        False, "--new", help="Only postings first seen since your last digest."
    ),
    record: bool = typer.Option(
        False,
        "--record/--no-record",
        help="Mark what this call shows `seen`, so `run` skips those leads for `seen_ttl_days` "
        "and the next `top` shows the following ones. Off by default: a plain `top` marks "
        "nothing `seen`. `--no-record` is that default, still accepted for scripts that spell "
        "it out.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output ranked postings as JSON."),
) -> None:
    """Rank open postings against your profile, on demand."""
    # On-demand ranking is PROGRAM.md §3.6.
    app_ctx = build_context(ctx.obj)
    output_console = Console(stderr=json_output)
    try:
        results = rank_open_postings(
            app_ctx.engine,
            app_ctx.settings,
            limit=n,
            include_ineligible=include_ineligible,
            include_non_swe=include_non_swe,
            include_zero_signal=include_zero_signal,
            include_over_seniority=include_over_seniority,
            include_hard_filter=include_hard_filter,
            include_duplicates=include_duplicates,
            include_slate_cap=include_slate_cap,
            include_cluster_cap=include_cluster_cap,
            include_lane_copy=include_lane_copy,
            include_handled=include_handled,
            include_applied=include_applied,
            only_new=new,
            output_console=output_console,
            record_surfaced=record,
        )
    except NoProfileError:
        output_console.print("no profile yet — run `boardwatch init` first")
        raise typer.Exit(code=1) from None
    except ProfileRowInvalid as exc:
        # Beside NoProfileError because they are the same class of answer: the profile cannot
        # be used. T7 made the parsers raise rather than fail closed, and without this the
        # operator gets a pydantic traceback naming a line in a library instead of the column
        # of their own profile row that needs editing.
        refuse_unusable_profile_row(exc, output_console)
    if json_output:
        # Printed to stderr, BEFORE the JSON: a script whose ranked array came back empty would
        # otherwise get `[]` with no reason at all, which is indistinguishable from "no matches
        # exist". This used to name only the handled and applied buckets, so a script whose array
        # was emptied by duplicate suppression was told nothing — the same leak the human path
        # had, reached by a different route. Every bucket names its own drain, on both paths.
        _print_hidden_notices(
            output_console,
            results,
            include_ineligible=include_ineligible,
            include_non_swe=include_non_swe,
            include_zero_signal=include_zero_signal,
            include_over_seniority=include_over_seniority,
            include_hard_filter=include_hard_filter,
            include_duplicates=include_duplicates,
            include_slate_cap=include_slate_cap,
            include_cluster_cap=include_cluster_cap,
            include_lane_copy=include_lane_copy,
            include_handled=include_handled,
            include_applied=include_applied,
        )
        console.print_json(
            json.dumps(
                [
                    {
                        "posting_id": p.posting_id,
                        "title": p.title,
                        "company": p.company,
                        "score": p.score.total,
                        "why": p.why,
                        "role": p.role,
                        # Emitted for every row, not only drained ones: `unmeasured` is how a
                        # script learns the zero-signal rule could not fire on a row it is
                        # about to trust.
                        "zero_signal": p.zero_signal,
                        "band": p.band,
                        "duplicate_of": p.duplicate_of,
                        "slate_capped_by": p.slate_capped_by,
                        "cluster_capped_by": p.cluster_capped_by,
                        "handled_as": p.handled_as,
                        "applied_as": p.applied_as,
                    }
                    for p in results.visible
                ]
            )
        )
        return
    # Printed before the empty-output guard, and regardless of whether anything was hidden:
    # this is the one state where the absence of a duplicate count means nothing was
    # measured. Nothing in the automated path writes identities — `scan` refreshes postings
    # but never recomputes their identity rows — so a single newly discovered posting closes
    # the completeness gate and disables suppression until the backfill is re-run by hand.
    if not results.identities_are_complete:
        output_console.print(
            "duplicate suppression is OFF: some open postings have no current-version "
            "identity, so 0 duplicates here means not measured, not none. Run "
            "`boardwatch identities backfill`.",
            markup=False,
        )
    if (
        not results.visible
        and not results.hidden_ineligible
        and not results.hidden_non_swe
        and not results.hidden_over_seniority
    ):
        if new:
            output_console.print("nothing new since your last digest")
        else:
            output_console.print("no open postings match your filters")
        # Still say what was hidden. Reaching here does NOT mean nothing was suppressed — the
        # duplicate, handled and applied buckets can each have emptied the list on their own.
        _print_hidden_notices(
            output_console,
            results,
            include_ineligible=include_ineligible,
            include_non_swe=include_non_swe,
            include_zero_signal=include_zero_signal,
            include_over_seniority=include_over_seniority,
            include_hard_filter=include_hard_filter,
            include_duplicates=include_duplicates,
            include_slate_cap=include_slate_cap,
            include_cluster_cap=include_cluster_cap,
            include_lane_copy=include_lane_copy,
            include_handled=include_handled,
            include_applied=include_applied,
        )
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("#", style="dim")
    table.add_column("Title")
    table.add_column("Company")
    table.add_column("Score")
    table.add_column("Eligibility", no_wrap=True)
    table.add_column("Why")
    for p in results.visible:
        table.add_row(
            str(p.posting_id), p.title, p.company,
            f"{p.score.total:.2f}", _verdict_token(p.verdict),
            _why_cell(p),
        )
    console.print(table)
    _print_hidden_notices(
        console,
        results,
        include_ineligible=include_ineligible,
        include_non_swe=include_non_swe,
        include_zero_signal=include_zero_signal,
        include_over_seniority=include_over_seniority,
        include_hard_filter=include_hard_filter,
        include_duplicates=include_duplicates,
        include_slate_cap=include_slate_cap,
        include_cluster_cap=include_cluster_cap,
        include_lane_copy=include_lane_copy,
        include_handled=include_handled,
        include_applied=include_applied,
    )
    print_next_step(
        console,
        "`boardwatch show <#>` for the full posting and eligibility evidence",
        "`boardwatch track add <#>` once you apply",
    )
