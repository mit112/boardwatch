"""Settings: config/data locations (§2.4) and documented defaults (D17, §3.4).

Path precedence:
  data_dir:   CLI --data-dir > config.toml data_dir > BOARDWATCH_DATA_DIR > platformdirs
  config_dir: BOARDWATCH_CONFIG_DIR > platformdirs
Config file: {config_dir}/config.toml; weights and politeness knobs are read at call
time per D17, so there is no caching layer to invalidate.

Secrets contract (P0-3): config.toml is the shareable config and never holds secrets.
Credentials come only from the environment (the opt-in LLM tier reads
BOARDWATCH_LLM_API_KEY); see core.secrets.resolve_secret. A persistent-secret file is
reserved at {config_dir}/secrets.toml but is not read yet. The opt-in LLM tier is off
by default; see core.features for the user-facing surface.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from platformdirs import user_config_dir, user_data_dir
from pydantic import BaseModel, ConfigDict, Field, field_validator

APP_NAME = "boardwatch"


class RankWeights(BaseModel):
    model_config = ConfigDict(frozen=True)

    skill_coverage: float = Field(default=0.50, ge=0.0, le=1.0)
    title_match: float = Field(default=0.25, ge=0.0, le=1.0)
    recency: float = Field(default=0.15, ge=0.0, le=1.0)
    location_fit: float = Field(default=0.10, ge=0.0, le=1.0)


class LLMTier(BaseModel):
    """Opt-in LLM tier config (D11, §5.1). Off by default; opt-in.

    Carries only non-secret knobs; the credential is never a field here (it comes from
    the environment via core.secrets), which keeps secrets out of every serialize path.
    Includes extraction knobs (eligibility_extraction, base_url) and call budgets
    (max_calls_per_run). max_calls_per_run bounds calls per invocation of the eligibility
    lane and per résumé in the tailor lane — it is not a per-run total (D-146).
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    provider: str | None = None  # e.g. "anthropic" | "openai"; provider-neutral
    model: str | None = None
    base_url: str | None = None
    eligibility_extraction: bool = False
    resume_tailoring: bool = False
    resume_tailoring_via_agent: bool = False  # gates subscription Tier B; no API key needed
    max_calls_per_run: int = Field(default=50, ge=1)


class GateTier(BaseModel):
    """T42: the headless final-eligibility-gate judge stage (D-477's "lever"). Off by
    default (multi-tenancy) — arming it is the operator's own decision, never this repo's.

    `claude_config_dir` names the `CLAUDE_CONFIG_DIR` the headless call runs under (the
    operator logs in once, interactively, under that directory — never a secret and never
    read from here: the credential lives wherever `claude` itself keeps it). `model`/
    `batch_size`/`call_timeout_s` are cost knobs, not correctness knobs — every seam around
    the call fails open regardless of their values (D-074).

    `depth` (T63) is how many ranked leads the judge SEES, against `--top`, which is how many
    the run delivers and tailors. `0` — the default and the behaviour that shipped — means
    "judge only the delivered shortlist". A value above `--top` ranks that many, judges the
    whole slate, then cuts back to `--top` before the lane split, so tier 2 drains as a QUEUE:
    a lead judged `eligible` today ranks in tier 1 tomorrow and is tailored then. A value at
    or below `--top` behaves exactly like `0`. It changes WHEN a posting is judged, never the
    verdict any posting receives.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    claude_config_dir: Path | None = None
    # A Claude alias, or `codex:<model>` for the operator's existing ChatGPT login.
    # Keep the namespace in the ledger/cache key so providers never share verdicts.
    model: str = "sonnet"
    batch_size: int = Field(default=13, ge=1)
    call_timeout_s: int = Field(default=300, ge=1)
    #: T565. The most seconds ONE full run may spend, in total, waiting for the judge's usage
    #: limit to lift before it asks the same batch again. `0` — the default — never waits, the
    #: behaviour before this field: the batch fails open. A `fresh_hours` pass never waits. It
    #: changes WHEN a lead is judged, never its verdict.
    limit_wait_s: int = Field(default=0, ge=0)
    #: The headless call's `--effort`. `None` passes no flag, so the CLI's own default applies —
    #: the behaviour before this field existed. Closed to the CLI's five levels, so a misspelt
    #: value fails at load rather than failing open on every batch of the run.
    #:
    #: A gate row records the level it was judged at, and the freshness test `run_gate_stage` and
    #: the T113 refresh apply keys on it, so changing it re-judges the standing queue within
    #: `refresh_budget` per run (T155). The lane reads do not key on it: until a lead is
    #: re-judged, its reading at the old level still counts.
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    depth: int = Field(default=0, ge=0)
    #: T113. How many STANDING-QUEUE leads a run may send to the judge because their gate reading
    #: is not current under the freshness key `run_gate_stage` applies. `0` — the default — sends
    #: none. A re-key strands every standing reading (D-547: 947 of 987) and a built lead is never
    #: on the slate again, so without this the damage never heals; with it, a full re-key drains in
    #: about `queue size / refresh_budget` runs and a steady-state run sends nearly nothing. It
    #: changes WHEN a lead is judged, never the verdict it receives — `depth`'s class exactly.
    refresh_budget: int = Field(default=0, ge=0)
    #: How many BACKLOG postings a run may send to the judge: filter-passing, in-field postings
    #: that ranked below the judged slate and carry no current gate reading, those with an earlier
    #: `eligible` reading under an older key first, then newest first. `0` — the default — sends
    #: none. Beyond `depth` a posting is never judged, so a good lead ranked below it stays in tier
    #: 2 forever; with this, each run judges a bounded slice and a lead the judge clears ranks in
    #: tier 1 on the next run. The stage delivers none of them — `depth`'s class exactly.
    backlog_budget: int = Field(default=0, ge=0)
    #: T366. The fewest readings the judge must already have written under its CURRENT identity
    #: (engine version, model, effort, facts, target band) before the value model trains on them.
    #: Below it the shadow records no scores at all — never zeros — so a new user, or one whose
    #: judge identity just changed, has no model until the readings exist. The model orders
    #: nothing; this only decides whether it exists.
    value_model_min_readings: int = Field(default=1000, ge=1)
    #: T367. Send the backlog in the value model's order: ever-eligible postings first, then an
    #: exploration share drawn at random (the control), then the rest by P(good)
    #: (`rank/backlog_order.py`). Off by default: the existing order stands. With no model (too
    #: few readings under the current judge) the existing order stands too. It changes WHEN a
    #: posting is judged, never the verdict it receives — `backlog_budget`'s class.
    backlog_value_order: bool = False
    #: T367. The share of the backlog budget, left after the ever-eligible postings, drawn
    #: uniformly at random from the other candidates, rounded down. Read only while
    #: `backlog_value_order` is on.
    backlog_exploration_share: float = Field(default=0.15, ge=0.0, le=1.0)
    #: Whether the judge's `seniority_fit` reading HOLDS a lead for review (2026-09-13).
    #:
    #: **Off by default, and the default is a measurement, not caution.** The reading is always
    #: asked for and always recorded — the cost of asking is a tenth field on a call already being
    #: made — but acting on it trades apply-lane VOLUME for precision, and that trade is the
    #: operator's. Validated against the audit's two strong judges (sonnet and opus) on the same
    #: items: haiku caught the senior bodies they found, and it also called ~18% of entry-level
    #: bodies senior. Armed, that parks good leads in review; disarmed,
    #: `seniority_judged_above_band` stays an empty bucket and the reading is still recorded, so
    #: the trade can be re-measured without re-judging anything.
    seniority_hold: bool = False
    #: T527. Ask a second, narrower question about each lead whose `seniority_fit` came back
    #: `unclear`, in the run that judges it; a `no` that quotes the ad makes the reading `no`
    #: (`llm/second_read.py`). Asked only under the `entry` band, and it holds a lead only while
    #: `seniority_hold` is on. Off by default: about one more call for every three batches.
    second_read: bool = False
    #: T531. Kinds of work the user does not want, one plain phrase each. With any declared, the
    #: second read also asks whether the ad's daily work is one of them, and asks it of the leads
    #: whose level read `yes` too. Read only while `second_read` is on. Empty by default: which
    #: work is unwanted is the user's, so none is shipped.
    unwanted_work: list[str] = Field(default_factory=list)


class NotifyTier(BaseModel):
    """Delivery channels for `boardwatch notify` (P5). Off by default; enabling a
    channel is the user's explicit opt-in to outbound delivery. The webhook URL is
    NOT a field here — it is a secret and comes only from the environment
    (BOARDWATCH_NOTIFY_WEBHOOK_URL) via core.secrets."""

    model_config = ConfigDict(frozen=True)

    desktop_enabled: bool = False
    webhook_enabled: bool = False


def _default_lane_new_companies_overrides() -> dict[str, int | Literal["unlimited"]]:
    """`Settings.lane_new_companies_per_run_overrides`'s shipped default, BUILT rather than a
    module-level literal: R9 (`tools/generalization/defaults.py`) bans a non-empty
    string-bearing collection default in this module outright, with no allowlist — the
    snapshot pin does not exempt it."""
    overrides: dict[str, int | Literal["unlimited"]] = {}
    overrides["jobapps"] = "unlimited"
    overrides["hiringcafe"] = "unlimited"
    return overrides


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    data_dir: Path
    config_dir: Path
    per_host_delay_seconds: float = Field(default=1.0, ge=0.25)  # §3.4 floor
    # WHERE the per-host clock starts. `False` (the default, and the behaviour that shipped)
    # measures the gap from the END of the previous request, so a host sees one request every
    # `per_host_delay_seconds` PLUS however long each one took — ~0.6 req/s at a 0.67 s response.
    # `True` measures from the START, which is what the delay reads as, and yields a true
    # 1/`per_host_delay_seconds` ceiling.
    #
    # It defaults OFF and stays off for everyone who does not ask, because turning it on is a
    # real increase in the load every third party sees (~0.6 -> 1.0 req/s per host) and that is
    # not a default this project may set on a user's behalf — the same line `scan_workers` and
    # `detail_fetch_budget` hold. The floor still applies either way: a request slower than the
    # delay paces itself.
    pace_from_request_start: bool = False
    retry_attempts: int = Field(default=3, ge=1, le=10)          # total attempts; 1 = no retry
    # Wall-clock budget for ONE `Fetcher` request, every attempt and backoff included. httpx's
    # own timeout is per OPERATION, so a host that trickles a byte every few seconds never trips
    # it and holds its per-host lock for as long as it likes (T192). 240 is three honoured
    # `Retry-After` pauses at RETRY_AFTER_CAP_SECONDS plus request time: at 120 a throttled
    # board never sent its third attempt and read as UNREACHABLE instead of HTTP 429 (T192b).
    fetch_deadline_seconds: float = Field(default=240.0, gt=0)
    busy_timeout_ms: int = 5000
    # A `running` row this old with no terminal status is a crashed/killed run, not one still
    # in flight (P3 slice 2, D-046). Age-based because `runs` carries no pid/heartbeat column.
    reap_stale_after_hours: int = Field(default=24, ge=1)
    # Ceiling raised from 8 (SP1). Run 2 measured the board scan at 178.6 min — 89.2% of a
    # 3 h 20 min run — so this is the one knob on the stage that dominates the run. Raising the
    # CEILING is not raising the rate: `politeness.py` paces per HOST and is untouched, so the
    # extra workers buy concurrency ACROSS hosts and none within one. Workday is the provider
    # that benefits, because it serves one host per tenant.
    #
    # The DEFAULT stays 4 deliberately. The right number is a property of the operator's box and
    # their fleet, so it belongs in their own `config.toml` and never in this line.
    scan_workers: int = Field(default=4, ge=1, le=32)
    # A board whose fetch is still running after this many seconds is recorded `failed` and its
    # worker abandoned, so one stuck board cannot hold the scan stage open (T192). It bounds a
    # BOARD — many requests — where `fetch_deadline_seconds` bounds one.
    board_deadline_seconds: float = Field(default=600.0, gt=0)
    # Multi-endpoint providers (SmartRecruiters) need one detail request per UNSEEN
    # posting because their list carries no bodies. Bounds a first scan of a large
    # board; exceeding it yields a partial snapshot, never a silent truncation.
    detail_fetch_budget: int = Field(default=50, ge=1, le=10000)
    # Skip the detail fetch of a posting whose listing already fails the ranker's title and
    # location vetoes (D-663). Off until an operator arms it: it decides what the corpus holds.
    listing_gate: bool = False
    follow_board_moves: bool = False
    # Force periodic revalidation of watched boards: a cached conditional-request validator
    # (ETag / Last-Modified) older than this is dropped, so the next scan refetches
    # unconditionally instead of trusting a possibly-stale upstream ETag forever. Without it a
    # server that keeps echoing the same validator yields silent 304s and permanently frozen
    # postings, with no self-healing path.
    validator_max_age_hours: int = Field(default=24, ge=1)
    # T340/T348 (D-721): the providers whose boards are read only to what is new on most nights,
    # with a full listing every `full_sweep_nights` nights, staggered by board (`scan/sweep.py`).
    # Only a full listing closes postings. Empty, so off: nothing is armed until the operator
    # names a provider, one at a time in the ruled order. A name outside the catalog is refused at
    # `config set` and reported on every scan; it is not refused here, so a stale name cannot stop
    # the daily run.
    head_scan_providers: tuple[str, ...] = ()
    full_sweep_nights: int = Field(default=7, ge=1)
    recency_half_life_days: float = 14.0
    # How long a job stays suppressed after being surfaced as a lead without a deliverable
    # being produced (P6 slice 2). The TTL is itself a drain: a job you were shown and did not
    # act on re-enters the shortlist after this, in case you missed it or the JD moved.
    # `built`/`skipped` are permanent and are not governed by this.
    seen_ttl_days: int = Field(default=7, ge=1)
    # T452: how long a watched board may go without posting or changing a job before its old jobs
    # are held for review instead of taking slate places (`store/dormant_boards.py`).
    dormant_board_days: int = Field(default=730, ge=1)
    location_filter_mode: Literal["soft", "hard"] = "soft"
    # Coverage imputed when a posting has no recognized skills at all (§3.6). Dropping
    # the component instead redistributes its 0.50 weight to whatever else scored well,
    # which is the "free 1" §3.6 forbids just as much as a punitive 0. The midpoint of
    # the component's own range needs no corpus statistic, so it stays D17-compatible.
    zero_skill_coverage_prior: float = Field(default=0.50, ge=0.0, le=1.0)
    # The JD-acquisition lanes the pipeline runs after the scan stage, by name. A LIST rather
    # than a boolean so lanes 2..N need another name here and never another flag.
    #
    # **Empty is not caution, it is Gate P3.** The gate needs 7 consecutive clean SCHEDULED
    # ticks; the live count belongs in STATE.md, not here, because a number in a comment goes
    # stale silently (this one read "0 of 7" while the store said 5). A lane is an unproven
    # network dependency against a host
    # nobody here operates, so arming one in the daily driver puts the streak at risk and buys
    # nothing the gate measures — the lane can be exercised by a manual `boardwatch run`, which
    # does not touch the counter. Arm it after a scratch run proves it, which is the same
    # build-then-arm order every prior network feature used.
    lanes_enabled: tuple[str, ...] = ()
    # How many companies a lane may add to the store per run, matching
    # `lanes.admission.DEFAULT_NEW_COMPANIES_PER_RUN`. "Breadth is last": a lane that reads an
    # aggregator sees thousands of employers, and adding a company's whole board is breadth, so
    # every addition is capped and both sides of the cap are reported. A company the store
    # ALREADY holds is admitted free and is not charged here — the cap counts reach added.
    lane_new_companies_per_run: int = Field(default=10, ge=0)
    # Per-lane override of the cap above, by lane name (`lanes.admission.CompanyBudget`). A lane
    # named here uses its own value instead of `lane_new_companies_per_run`; any other lane is
    # unaffected. "unlimited" — a string, not 0 — is the sentinel for no cap: 0 already means
    # something real and different on this knob (`CompanyBudget`'s off switch, admit nothing and
    # still report every refusal), so reusing it here would collide with that meaning for a lane
    # an operator later maps to 0 on purpose.
    #
    # Ships with `jobapps` uncapped: its whole source tree caps out around 38-45 companies
    # total (28 refused to the shared cap in one measured run), so capping it slows reach for a
    # lane an operator already curates and buys nothing.
    #
    # `hiringcafe` is uncapped for the SAME KIND of reason — a bounded source, not a stream.
    # Its search window is `dateFetchedPastNDays: 7`, a rolling pool that RECIRCULATES, so the
    # same companies are offered back every run and the cap only slows a fixed backlog down.
    # Measured over runs 116-127 in a stable regime: per-run refusals fell monotonically
    # 240 -> 193 while the cap admitted 10 a run, the cumulative union of never-before-seen
    # companies moved 250 -> 273 (mean 2.3 genuinely new per run), and consecutive-run overlap
    # ran 0.90-0.96 Jaccard. Uncapped it drains in ONE run and then costs a couple of
    # admissions a run.
    #
    # **LinkedIn is deliberately NOT listed here, and the reason recorded until 2026-09-01 was
    # FALSE.** It said a lane company "becomes `watched=1` and joins the 379-board scan floor
    # PERMANENTLY". It does not: `queries.upsert_lane_company` writes `watched=False` and its
    # docstring calls that load-bearing (D-285), the only writers that set `watched=1` are
    # `companies add`/`import`, and the store agrees — 485 of 499 `source='lane'` rows are
    # unwatched while `boards_attempted` sat flat at 379 for seven consecutive runs during which
    # the lanes admitted 250 companies. Lane admission has NO scan cost at all.
    #
    # The true reason LinkedIn stays capped is that it is an UNBOUNDED STREAM where hiringcafe
    # is a pool, and a worse one per posting. Its window is `f_TPR=r86400` — a fresh 24-hour
    # slice every run. Measured over runs 129-139: the cumulative union of distinct companies
    # went 187 -> 1,294 with NO saturation, a mean 123 genuinely new per run, consecutive
    # Jaccard 0.075-0.49 (median ~0.16), and exactly ONE company refused in all ten runs. And
    # on quality it is the worst measured source: 13.4 eligible per 1,000 open postings in run
    # 139 against a curated-board baseline of 33.4 and hiringcafe's 45.9. Uncapping it would go
    # `lane_posting_budget`-bound immediately and drag that budget behind it, which is the
    # genuinely unbounded lever. Raise it to a larger FIXED number if reach there is wanted.
    #
    # A `"<lane>.tier1"` key bounds that lane's TIER-1 admissions SEPARATELY from its own cap
    # above, and is read by `pipeline.runner._lane_tier1_budget`. Two lanes have tiers. LinkedIn's
    # tier 1 is the top employers (`LanePreference.top_employer`, D-829): they add no board to the
    # scan and every ad still costs one of `lane_posting_budget`, so "unlimited" is a safe bound
    # there. Indeed's is not:
    # a tier-1 hit dereferences to a SUPPORTED employer board that is watched on admission and
    # then carried by every later scan independently of Indeed, while a tier-2 hit is an
    # `indeed`-keyed row nothing will ever scan (D-452). One cap could not tell them apart, and
    # run 149 measured what the difference is worth — gate 1 26.5% -> 28.8% with `lane-only` and
    # `absent` falling TOGETHER — but also why "unlimited" is the wrong permanent setting: Indeed
    # is a stream, so an uncapped lane auto-watches ~58 new boards a run at ~9.33 s of scan time
    # each, forever (D-459). `"indeed.tier1"` is how tier 1 gets a bound of its own instead.
    #
    # NO `.tier1` KEY SHIPS, and the absence is load-bearing: with it absent, tier 1 charges the
    # lane's own cap exactly as it always has, so upgrading moves no tenant's admissions.
    lane_new_companies_per_run_overrides: dict[str, int | Literal["unlimited"]] = Field(
        default_factory=_default_lane_new_companies_overrides
    )
    # Hard ceiling on JD-body requests one lane may make in one run. A body costs one GET, so
    # this is the lane's whole network cost.
    #
    # Floor of 1, NOT 0. A budget of 0 admits companies and then records every one of their
    # postings `not_attemptable`, which makes `attempted > 0` with `resolved == 0` — the exact
    # signature of `AcquisitionTally.is_silent_outage`. Every run would print SILENT OUTAGE
    # while behaving as configured, which is the cry-wolf failure that predicate's own
    # docstring exists to avoid. Disarming a lane is what `lanes_enabled` is for.
    lane_posting_budget: int = Field(default=60, ge=1)
    # How many search pages a lane requests per facet. Only a lane whose search exposes a
    # working page parameter reads it: LinkedIn's `start=` is a real ITEM offset (10 cards to a
    # page) and hiring.cafe's `&page=` is a page number, both measured against the live host.
    # The job-apps lane reads a local directory and has no search to page.
    #
    # **Default 1, which is byte-for-byte the behaviour every lane shipped with.** The knob
    # multiplies SEARCH requests per run by up to this factor against a host nobody here
    # operates, so the default must move no existing user's request volume; an operator raising
    # it is opting into a cost they can see. Floor of 1, not 0: 0 fetches no search page at all,
    # which reports a lane that found nothing rather than one that was told not to look —
    # disarming a lane is what `lanes_enabled` is for.
    lane_search_pages: int = Field(default=1, ge=1)
    # User-supplied geographic hubs for LinkedIn search nets. Empty is inert: no net is built,
    # so existing users' request shapes and counts stay unchanged, and no country's metros are
    # encoded in the default.
    lane_search_hubs: tuple[str, ...] = ()
    # The public GitHub job lists (`owner/repo`) that `companies discover` and the JSON-LD lane's
    # seed discovery read (`lanes/github_lists.py`). Empty is inert: nothing is fetched and both
    # report `no_lists`, because which lists fit is a tenant's field and seniority, not code.
    lane_github_lists: tuple[str, ...] = ()
    lane_hub_combos_per_run: int = Field(default=12, ge=0)
    lane_hub_distance_miles: int = Field(default=25, ge=0)
    # How many per-COMPANY LinkedIn search cells a run buys: one target title asked at one
    # employer the store already watches (`facets.company_nets`, D-433). This is the axis the
    # profile facets and the hub nets do not have -- they ask WHAT and WHERE, never AT WHOM.
    #
    # **Default 0, which is OFF, exactly as every lane here ships disarmed.** Arming it is an
    # operator decision because it spends two budgets that are already committed: search requests
    # against a host nobody here operates, and slots in the per-run new-company cap, which a
    # company cell takes ahead of the hub nets because a cell's own employer lands early in the
    # round-robin interleave. Measured 2026-09-02: the LinkedIn cap is 50 and recent runs used
    # 29-49 of it.
    #
    # **N cells cost AT LEAST N cap slots, and the upper bound is NOT established.** A cell would
    # cost exactly one only if a quoted-phrase keyword search returned cards solely from the named
    # employer, and that has not been probed -- `admits` is asked per distinct company slug in the
    # merged card pool, so a cell surfacing a staffing agency or a partner charges for that too.
    # Stated rather than assumed, because the first armed run MEASURES it: the funnel reports
    # `admitted` and `refused` per lane, so read that split before raising this knob.
    #
    # **12 is the sized value, not the default** (owner's call, 2026-09-02): against 443 watched
    # companies it is a full pass every ~37 runs -- ~6 days at the measured cadence of 83 runs in
    # 14 days -- which is what makes the result readable at all. See `MAX_COMPANY_FACET_TERMS`
    # for why the term axis is 1 and not 14.
    lane_company_combos_per_run: int = Field(default=0, ge=0)
    # The Indeed lane's own page ceiling and page size, kept OFF `lane_search_pages` on purpose.
    # That knob is shared, and the two lanes it already serves buy ~10 (LinkedIn) and ~150
    # (hiring.cafe) listings a page against Indeed's 100 — so one number cannot mean the same
    # thing in all three, and an operator raising depth for LinkedIn would silently multiply
    # requests against a host whose whole approval rests on the volume staying small.
    #
    # Default 1 x 100 is the shape that was measured (one request, 0.57 s, 100 hits, every body
    # inline). Floor of 1 on both, for the reason `lane_search_pages` states: 0 fetches nothing
    # and reports a lane that found nothing rather than one that was told not to look —
    # disarming a lane is what `lanes_enabled` is for.
    indeed_search_pages: int = Field(default=1, ge=1)
    # Ceiling of 100 as well as a floor, which the other page knobs do not have. 100 is the only
    # page size ever measured against this endpoint and is the value the reference implementation
    # hardcodes; above it the response is unmeasured. An out-of-catalog request against a host
    # nobody here operates is a guess, so this refuses rather than sending one.
    indeed_results_per_page: int = Field(default=100, ge=1, le=100)
    # Where job-apps writes its discovery output (its `APPLY_QUEUE`), for the `jobapps` lane.
    #
    # A machine-local PATH, so there is no neutral default and None is the honest one: the lane
    # raises `JobAppsSourceError` without it, which `_run_lanes` reports into `summary.errors`
    # rather than recording an empty result nobody can tell from a quiet feed. Unset is also
    # why registering the lane cannot change any existing run — `lanes_enabled` ships empty and
    # this ships None, so both have to be set before anything reads a byte.
    #
    # Not a secret and not personal data: it is a directory on the operator's own disk, so it
    # belongs in `config.toml` beside `data_dir` rather than in the environment.
    jobapps_discovery_dir: Path | None = None
    # D-393 item 4 ("one queue"). job-apps MOVES a posting's folder out of the discovery tree
    # when it promotes it, so boardwatch loses sight of a posting at exactly the moment it
    # becomes one the owner is working. Measured: the discovery tree holds 190 records while the
    # promoted queue holds 737 -- and 737 is the figure the lane's own docstring was written
    # against, before the drain. This is a SECOND root, not a replacement: the two hold different
    # populations and both are wanted.
    #
    # Same reasoning as the field above -- a directory on the operator's own disk, not a secret,
    # and `None` until they set it, so nothing changes for an instance that does not.
    jobapps_queue_dir: Path | None = None
    # D-325 — the measured-death sweep. `postings` under a company with `watched = 0` get no
    # absence signal from any board scan (D-314), so the only evidence available is the stored
    # URL answering 404/410 twice. Both knobs bound the COST of asking, never the verdict.
    #
    # A probe costs ~0.97 s, so the budget is the sweep's whole run-time contribution: 50 probes
    # is under a minute, and at the daily driver's ~3 h cadence that is ~400 rows a day against
    # a class growing ~182/day. Floor of 0, and 0 is a real setting — it disarms the sweep while
    # still reporting the whole due population as `budget_refused`, so a disarmed check reads as
    # refused work rather than as a clean corpus.
    #
    # T90 — size it from the funnel, not from this default. `budget_refused` on the `death_probe`
    # stage says how much of the due class the sweep never reached, and the sweep now probes rows
    # carrying a STANDING LEAD first, so the first rows the budget buys are the ones whose death
    # the owner feels. The useful reading is therefore "is the budget at least as large as the
    # standing-lead population?": at that size every held row is asked about once per TTL and the
    # rest of `budget_refused` is ordinary backlog. Run 433 read 50 of 13,101 due with 400 leads
    # standing, which is why raising it is the operator's move in `config.toml` and not a change
    # to this default — the cost is linear in wall-clock and only they know the run's budget.
    death_probe_budget: int = Field(default=50, ge=0)
    # T89 — the same cap for the ATS list-API half, whose probe unit is the COMPANY: one GET of
    # `api.ashbyhq.com` / `boards-api.greenhouse.io` / `api.lever.co` answers every open row a
    # company holds. Measured live 2026-09-17, 60 such companies held 246 open rows, so 100
    # companies buys ~410 rows of coverage for 100 requests — where the URL half spends one
    # request per row and, on those same two hosts, gets `alive` for a posting that is dead.
    # Floor of 0, and 0 is a real setting for the same reason the budget above has one: it
    # disarms this half while still reporting the whole due company set as `companies_refused`.
    death_probe_company_budget: int = Field(default=100, ge=0)
    # How long a probed row is left alone, so a posting is asked about once a day whatever the run
    # cadence, and the budget spreads across the class instead of re-asking the same head every
    # three hours. 20 h and not 24 (D-800): the sweep starts at another minute every night, and at
    # 24 h a row asked at 04:45 is not due at 04:40, so it was asked every second night.
    death_probe_ttl_hours: int = Field(default=20, ge=1)
    # T344 (D-718) — hosts whose answer has never closed a posting, named as the funnel's
    # `death_probe.cost` rows name them (`www.indeed.com`, not a URL). Their due rows are asked
    # after every other due row and take no never-asked reserve slot, so the budget goes to rows
    # that can close. Empty by default: which hosts never close is measured per install, from
    # that cost table, and nothing changes until the operator lists one.
    death_probe_last_hosts: tuple[str, ...] = ()
    # T91 — the Greenhouse application-form fetch. Bounds the GETs one queue sync may spend
    # asking boards for the form behind a delivered lead, never the verdict and never the cache
    # reads: a form already stored under a lead's current posting version is free forever.
    #
    # 100 against a measured 22 Greenhouse leads in a 400-lead apply lane, so the steady state is
    # the leads delivered since the last run and the budget is slack rather than a throttle. It
    # exists for the FIRST run after a backlog, where the whole delivered set is uncached at once.
    # Floor of 0, and 0 is a real setting: it disarms the fetch while still reporting the whole
    # candidate population as refused, so a disarmed pass reads as declined work rather than as a
    # queue with no hard stops in it.
    form_question_fetch_budget: int = Field(default=100, ge=0)
    # The adaptive slate's upper bound. `0` — the default — delivers exactly `--top`, the fixed
    # slate that shipped. Above `--top`, the run ranks this deep and the delivered slate grows past
    # `--top` ONLY by every tier 0-1 lead (`top_cmd._rank_tier`: entry-marked software titles for
    # an entry-band profile, and decided-eligible software leads) that survived liveness and the
    # gate: size = min(ceiling, max(top, tier 0-1 survivors)). A busy day stops cutting those
    # leads for want of a slot; a quiet day still fills to `--top`. A ceiling at or below `--top`
    # changes nothing. SEAT COST: a ceiling above `gate.depth` is also the rank depth, so with the
    # gate armed the judge sees up to `slate_ceiling` leads per run, not `gate.depth`.
    slate_ceiling: int = Field(default=0, ge=0)
    # The share of each ranked tier reserved for leads whose apply link goes straight to a form the
    # owner's fill tool handles (`apply-routes.toml` `auto_hosts`, not an aggregator copy). `0.0` -
    # the default - ranks by score alone, byte-for-byte. It only REORDERS within a tier, so a
    # tier-3 direct lead never passes a tier-1 lead, and a shortage of direct leads leaves the
    # slots to the rest. Without an `apply-routes.toml` it does nothing and says so.
    slate_direct_share: float = Field(default=0.0, ge=0.0, le=1.0)
    weights: RankWeights = Field(default_factory=RankWeights)
    llm: LLMTier = Field(default_factory=LLMTier)
    notify: NotifyTier = Field(default_factory=NotifyTier)
    gate: GateTier = Field(default_factory=GateTier)

    @field_validator("lane_github_lists")
    @classmethod
    def _github_lists_are_owner_repo(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # Refused at the edit, not at the fetch: each entry is spliced into a raw.githubusercontent
        # URL path, and a value that is not one `owner/repo` pair would address some other file.
        for repo in value:
            if re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo) is None:
                raise ValueError(f"lane_github_lists entry {repo!r} is not an owner/repo pair")
        return value

    @field_validator("lane_new_companies_per_run_overrides")
    @classmethod
    def _lane_overrides_are_non_negative(
        cls, value: dict[str, int | Literal["unlimited"]]
    ) -> dict[str, int | Literal["unlimited"]]:
        # Same floor as `lane_new_companies_per_run: Field(ge=0)`. A negative override is a
        # typo, and `CompanyBudget` would otherwise raise it deep inside a run rather than at
        # the edit that caused it.
        for lane, cap in value.items():
            if isinstance(cap, int) and cap < 0:
                raise ValueError(
                    f"lane_new_companies_per_run_overrides[{lane!r}] cannot be negative: {cap}"
                )
        return value


def default_config_dir() -> Path:
    env = os.environ.get("BOARDWATCH_CONFIG_DIR")
    return Path(env) if env else Path(user_config_dir(APP_NAME))


def default_data_dir() -> Path:
    env = os.environ.get("BOARDWATCH_DATA_DIR")
    return Path(env) if env else Path(user_data_dir(APP_NAME))


def load_settings(data_dir: Path | None = None) -> Settings:
    config_dir = default_config_dir()
    raw: dict[str, Any] = {}
    config_file = config_dir / "config.toml"
    if config_file.is_file():
        raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw.pop("config_dir", None)
    file_data_dir = raw.pop("data_dir", None)
    resolved = data_dir or (Path(str(file_data_dir)) if file_data_dir else default_data_dir())
    return Settings(data_dir=resolved, config_dir=config_dir, **raw)
