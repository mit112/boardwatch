"""Pinned defaults. Changing any value here is a deliberate, reviewed act.

The class labels are reviewer guidance, not a filter: everything is snapshotted,
because letting the author classify a field decides whether it gets scrutiny, and
that is the judgment call this system is designed not to rely on. A 'preference'
change deserves the question "is this neutral, or is it one user's taste?".
"""

from __future__ import annotations

EXPECTED_SETTINGS_DEFAULTS: dict[str, object] = {
    "Settings.data_dir": "REQUIRED",
    "Settings.config_dir": "REQUIRED",
    "Settings.per_host_delay_seconds": 1.0,
    "Settings.pace_from_request_start": False,
    "Settings.retry_attempts": 3,
    "Settings.fetch_deadline_seconds": 240.0,
    "Settings.busy_timeout_ms": 5000,
    "Settings.reap_stale_after_hours": 24,
    "Settings.scan_workers": 4,
    "Settings.board_deadline_seconds": 600.0,
    "Settings.detail_fetch_budget": 50,
    "Settings.listing_gate": False,
    # Acquisition is opt-in: leave the user's watch list alone until explicitly enabled.
    "Settings.follow_board_moves": False,
    # A revalidation bound, not a preference: after this many hours a board's cached ETag/
    # Last-Modified is dropped and refetched unconditionally, so a permanently-stale upstream
    # validator cannot freeze a board forever. 24 is neutral — one day caps the silent-staleness
    # window at a natural period and says nothing about roles, geography or field.
    "Settings.validator_max_age_hours": 24,
    # T340/T348: off until the operator names a provider, and a sweep interval of one week. Neutral
    # by construction: they decide how much of a board is read on a night, for every tenant of a
    # provider alike, and say nothing about roles, seniority, geography or field.
    "Settings.head_scan_providers": (),
    "Settings.full_sweep_nights": 7,
    "Settings.recency_half_life_days": 14.0,
    # How long a surfaced-but-unbuilt job stays suppressed (P6 slice 2). 7 is neutral: one
    # week is the shortest period that outlives a single work week, so a job shown on Monday
    # is not re-served on Tuesday and is not withheld past the next weekly review. It encodes
    # no preference about roles, seniority, geography or field.
    "Settings.seen_ttl_days": 7,
    # Neutral: an age read from the board itself. It names no site, employer, role or geography.
    "Settings.dormant_board_days": 730,
    "Settings.location_filter_mode": "soft",
    "Settings.zero_skill_coverage_prior": 0.50,
    # Empty ships every lane OFF. Neutral by construction — a lane is an unproven network
    # dependency, and an empty list encodes no view about roles, geography or field.
    "Settings.lanes_enabled": (),
    # How many companies a lane may ADD per run, and how many JD bodies it may fetch. Both are
    # caps on acquisition cost, not preferences: they bound the request budget against a host
    # nobody here operates and say nothing about which postings are wanted.
    "Settings.lane_new_companies_per_run": 10,
    # Per-lane override of the cap above. `jobapps` ships uncapped: its whole source tree caps
    # out around 38-45 companies total, so a cap buys nothing but slows reach for a lane an
    # operator already curates. Not neutral in the "says nothing about roles/geography/field"
    # sense the other lane knobs are — it names a SPECIFIC lane — but it is still an acquisition
    # cost knob, not a ranking preference, which is the axis this table classifies on.
    #
    # `hiringcafe` added 2026-09-01 (D-405), and the neutrality question R10 exists to force is
    # answered on the LANE, not on this operator's data: hiring.cafe's search window is
    # `dateFetchedPastNDays: 7`, a rolling pool that recirculates the same employers every run
    # for ANY user of it, so the cap can only slow a fixed backlog rather than bound a stream.
    # Nothing about the entry depends on which roles, geography or field the operator wants.
    # The acquisition cost it could still grow — network requests — remains bounded by
    # `lane_posting_budget`, which is unchanged and which is the knob that actually caps spend.
    # `linkedin` is deliberately absent: its window is a fresh 24-hour slice, measured at ~123
    # genuinely new companies per run with no saturation over ten runs, so uncapping it would
    # bound nothing.
    "Settings.lane_new_companies_per_run_overrides": {
        "jobapps": "unlimited",
        "hiringcafe": "unlimited",
    },
    "Settings.lane_posting_budget": 60,
    # Search pages per facet. 1 is the neutral default because it is the behaviour that shipped:
    # it adds no request to any existing user's run and encodes no view about roles, seniority,
    # geography or field — only how deep into a result set an operator has chosen to read.
    "Settings.lane_search_pages": 1,
    # Empty is inert: hub nets are not built until the user supplies their own geographies. No
    # country is encoded in the default, so the acquisition feature is neutral across tenants.
    "Settings.lane_search_hubs": (),
    # Empty is inert: no list is fetched until the user names their own. Which lists fit is a
    # field and seniority choice, so no repo is encoded in the default (DESIGN-T183 E2).
    "Settings.lane_github_lists": (),
    "Settings.lane_hub_combos_per_run": 12,
    "Settings.lane_hub_distance_miles": 25,
    # Per-company LinkedIn search cells per run. 0 is the neutral default on both counts this
    # table asks about. It is OFF, so it adds no request to any existing user's run; and the
    # feature it disarms names no company in code — the ring is read from the tenant's OWN
    # watched boards (`queries.watched_company_names`), so a user watching hospital boards gets
    # hospital names by the same path. The one number the module does hold,
    # `facets.MAX_COMPANY_FACET_TERMS = 1`, is a ceiling on how many of the tenant's own target
    # titles each cell carries — arithmetic about rotation length, not a view about roles.
    "Settings.lane_company_combos_per_run": 0,
    # The Indeed lane's page ceiling and page size. Neutral on the axis this table classifies on:
    # both bound how much the lane may ASK for, and neither says anything about roles, seniority,
    # geography or field. 1 x 100 is the shape that was measured, so the defaults add no request
    # to any run beyond the one the lane makes by existing — and the lane itself is off until an
    # operator names it in `lanes_enabled`.
    "Settings.indeed_search_pages": 1,
    "Settings.indeed_results_per_page": 100,
    # D-385. A machine-local path with no neutral default: any value here would be one
    # operator's filesystem. None ships the `jobapps` lane inert, and it encodes no view about
    # roles, seniority, geography or field.
    "Settings.jobapps_discovery_dir": None,
    "Settings.jobapps_queue_dir": None,
    # D-325. Caps on how much the measured-death sweep may ASK, not on what it may conclude:
    # 50 probes is under a minute of a run, and 24 hours is one natural period between asking
    # the same posting twice. Neutral by construction — neither says anything about roles,
    # seniority, geography or field, and a run reports both sides of the budget either way.
    "Settings.death_probe_budget": 50,
    # T89. The same kind of cap one level up: how many BOARDS the list-API half may read per
    # run. Neutral by construction — it names three ATS vendors, which is a statement about
    # which APIs publish a whole board, not about roles, seniority, geography or field, and any
    # tenant of those vendors gets the identical treatment.
    "Settings.death_probe_company_budget": 100,
    "Settings.death_probe_ttl_hours": 20,
    # Empty: which hosts never close a posting is measured per install (T344).
    "Settings.death_probe_last_hosts": (),
    # How many application forms one queue sync may fetch. Neutral by construction: it bounds
    # the COST of asking a board a question and encodes no view about roles, seniority,
    # geography, field or work authorization -- the hold it can produce applies to every
    # profile status alike, because the reader answers the question, not a rule.
    "Settings.form_question_fetch_budget": 100,
    # The adaptive slate's upper bound. 0 ships the fixed `--top` slate byte-for-byte. Neutral by
    # construction: it bounds how MANY leads one run delivers, and which leads count as decided-good
    # is the ranker's tier rule, already profile-driven — it encodes no view about roles,
    # seniority, geography or field.
    "Settings.slate_ceiling": 0,
    # 0.0 ranks by score alone, byte-for-byte. Neutral by construction: it names no host, role,
    # seniority, geography or field - which links count as direct is the owner's own
    # `apply-routes.toml`, and without one the setting does nothing.
    "Settings.slate_direct_share": 0.0,
    "Settings.weights": {
        "skill_coverage": 0.5,
        "title_match": 0.25,
        "recency": 0.15,
        "location_fit": 0.1,
    },
    "Settings.llm": {
        "enabled": False,
        "provider": None,
        "model": None,
        "base_url": None,
        "eligibility_extraction": False,
        "resume_tailoring": False,
        "resume_tailoring_via_agent": False,
        "max_calls_per_run": 50,
    },
    "RankWeights.skill_coverage": 0.5,
    "RankWeights.title_match": 0.25,
    "RankWeights.recency": 0.15,
    "RankWeights.location_fit": 0.1,
    "LLMTier.enabled": False,
    "LLMTier.provider": None,
    "LLMTier.model": None,
    "LLMTier.base_url": None,
    "LLMTier.eligibility_extraction": False,
    "LLMTier.resume_tailoring": False,
    "LLMTier.resume_tailoring_via_agent": False,
    "LLMTier.max_calls_per_run": 50,
    "Settings.notify": {
        "desktop_enabled": False,
        "webhook_enabled": False,
    },
    "NotifyTier.desktop_enabled": False,
    "NotifyTier.webhook_enabled": False,
    # T42. Off by default (multi-tenancy) — arming the headless final-eligibility-gate judge
    # is the operator's own act, never something a fresh install or a new tenant inherits.
    # `claude_config_dir` is machine-local (None ships inert, same reasoning as
    # jobapps_discovery_dir); `model`/`effort`/`batch_size`/`call_timeout_s`/`depth`/
    # `refresh_budget`/`backlog_budget` are cost knobs that say nothing about roles, seniority,
    # geography or field. `limit_wait_s` is one too: how long a run waits out the judge's usage
    # limit, 0 = never.
    #
    # `seniority_hold` is OFF for the same reason `enabled` is, and it is NEUTRAL despite its
    # name: it does not encode a view about which seniority anyone should target — the target
    # band is per-user profile data — it only decides whether the judge's reading of a JD's
    # seniority may HOLD a lead for review. Acting on it trades apply-lane volume for precision
    # (measured 2026-09-13: the reading catches the senior bodies two stronger judges found and
    # also calls ~18% of entry-level bodies senior), and that trade is the operator's to make on
    # their own queue, never one a fresh install inherits.
    "Settings.gate": {
        "enabled": False,
        "claude_config_dir": None,
        "model": "sonnet",
        "batch_size": 13,
        "call_timeout_s": 300,
        "limit_wait_s": 0,
        "effort": None,
        "depth": 0,
        "refresh_budget": 0,
        "backlog_budget": 0,
        "value_model_min_readings": 1000,
        "backlog_value_order": False,
        "backlog_exploration_share": 0.15,
        "seniority_hold": False,
        "second_read": False,
        "unwanted_work": [],
    },
    "GateTier.enabled": False,
    "GateTier.claude_config_dir": None,
    "GateTier.model": "sonnet",
    "GateTier.batch_size": 13,
    "GateTier.call_timeout_s": 300,
    "GateTier.limit_wait_s": 0,
    "GateTier.effort": None,
    "GateTier.depth": 0,
    "GateTier.refresh_budget": 0,
    "GateTier.backlog_budget": 0,
    "GateTier.value_model_min_readings": 1000,
    "GateTier.backlog_value_order": False,
    "GateTier.backlog_exploration_share": 0.15,
    "GateTier.seniority_hold": False,
    "GateTier.second_read": False,
    "GateTier.unwanted_work": [],
}

SETTINGS_FIELD_CLASS: dict[str, str] = {
    "Settings.data_dir": "path",
    "Settings.config_dir": "path",
    "Settings.per_host_delay_seconds": "operational",
    "Settings.pace_from_request_start": "operational",
    "Settings.retry_attempts": "operational",
    "Settings.fetch_deadline_seconds": "operational",
    "Settings.busy_timeout_ms": "operational",
    "Settings.reap_stale_after_hours": "operational",
    "Settings.scan_workers": "operational",
    "Settings.board_deadline_seconds": "operational",
    "Settings.detail_fetch_budget": "operational",
    "Settings.listing_gate": "operational",
    "Settings.follow_board_moves": "capability",
    "Settings.validator_max_age_hours": "operational",
    "Settings.head_scan_providers": "operational",
    "Settings.full_sweep_nights": "operational",
    "Settings.recency_half_life_days": "preference",
    "Settings.seen_ttl_days": "preference",
    "Settings.dormant_board_days": "preference",
    "Settings.location_filter_mode": "preference",
    "Settings.zero_skill_coverage_prior": "preference",
    "Settings.lanes_enabled": "capability",
    "Settings.lane_new_companies_per_run": "operational",
    "Settings.lane_new_companies_per_run_overrides": "operational",
    "Settings.lane_posting_budget": "operational",
    "Settings.lane_search_pages": "operational",
    "Settings.lane_search_hubs": "preference",
    "Settings.lane_github_lists": "preference",
    "Settings.lane_hub_combos_per_run": "operational",
    "Settings.lane_company_combos_per_run": "operational",
    "Settings.lane_hub_distance_miles": "operational",
    "Settings.indeed_search_pages": "operational",
    "Settings.indeed_results_per_page": "operational",
    "Settings.jobapps_discovery_dir": "path",
    "Settings.jobapps_queue_dir": "path",
    "Settings.death_probe_budget": "operational",
    "Settings.death_probe_company_budget": "operational",
    "Settings.death_probe_ttl_hours": "operational",
    "Settings.death_probe_last_hosts": "operational",
    "Settings.form_question_fetch_budget": "operational",
    "Settings.slate_ceiling": "operational",
    "Settings.slate_direct_share": "operational",
    "Settings.weights": "preference",
    "Settings.llm": "capability",
    "RankWeights.skill_coverage": "preference",
    "RankWeights.title_match": "preference",
    "RankWeights.recency": "preference",
    "RankWeights.location_fit": "preference",
    "LLMTier.enabled": "capability",
    "LLMTier.provider": "capability",
    "LLMTier.model": "capability",
    "LLMTier.base_url": "capability",
    "LLMTier.eligibility_extraction": "capability",
    "LLMTier.resume_tailoring": "capability",
    "LLMTier.resume_tailoring_via_agent": "capability",
    "LLMTier.max_calls_per_run": "operational",
    "Settings.notify": "capability",
    "NotifyTier.desktop_enabled": "capability",
    "NotifyTier.webhook_enabled": "capability",
    "Settings.gate": "capability",
    "GateTier.enabled": "capability",
    "GateTier.claude_config_dir": "path",
    "GateTier.model": "capability",
    "GateTier.batch_size": "operational",
    "GateTier.call_timeout_s": "operational",
    "GateTier.limit_wait_s": "operational",
    "GateTier.effort": "capability",
    "GateTier.depth": "operational",
    "GateTier.refresh_budget": "operational",
    "GateTier.backlog_budget": "operational",
    "GateTier.value_model_min_readings": "operational",
    "GateTier.backlog_value_order": "operational",
    "GateTier.backlog_exploration_share": "operational",
    "GateTier.seniority_hold": "capability",
    "GateTier.second_read": "capability",
    "GateTier.unwanted_work": "preference",
}

# Preference-bearing parameter defaults, which live outside the settings models.
# score_posting.half_life_days duplicates Settings.recency_half_life_days.
EXPECTED_PARAM_DEFAULTS: dict[str, str] = {
    "score_posting.half_life_days": "14.0",
    # Duplicates Settings.zero_skill_coverage_prior. Neutral by construction: the midpoint
    # of the component's own range, chosen so it needs no corpus statistic. A 0.0 here would
    # be the punitive default §3.6 forbids, so the value is worth re-reading on any change.
    "score_posting.zero_skill_prior": "0.50",
    # Pseudo-count that shrinks skill_coverage toward zero_skill_prior. Not user-specific and
    # deliberately NOT a Settings field: reports/manifest.py hashes the ranking knobs into the
    # config hash, so a sibling setting would stale every ledger disposition and owe a drain
    # for a change that alters no verdict. 1.0 is add-one smoothing — the smallest value that
    # clears the thin-JD false positives out of the delivered slate; 0.0 restores the raw ratio.
    "score_posting.coverage_pseudo_count": "1.0",
    # The SHIPPED location catalog (DESIGN-T183 B3), which only holds the `usa` positive pack. It
    # is geography, not a target: which countries count is the profile's `target_countries`, and
    # undeclared targets make both hard location clauses inert whatever this default holds. A
    # second country's pack is tenant data (owner ruling Q6) and would be passed, never shipped.
    "hard_filter_verdict.location_packs": "BUNDLED_PACKS",
    "passes_hard_filters.location_packs": "BUNDLED_PACKS",
}

# The init wizard's prompt defaults, in source order. Every profile and filter
# prompt must stay empty: a default here would be one user's answer shipped to all.
# Each entry is the LITERAL source spelling of the prompt/default (via
# ast.get_source_segment), not an ast.unparse rendering: unparse re-quotes nested-quote
# f-strings differently across CPython patch releases and made this snapshot flake on CI.
EXPECTED_INIT_PROMPTS: tuple[tuple[str, str, str | None], ...] = (
    # P2 item 8, the role-taxonomy gatherer (defined above `init`, so first in source order).
    # The only vocabulary shown is the bundled-field catalog; every family and word is the
    # user's own answer, and blank skips (the role gate then abstains).
    (
        "prompt",
        'f"Your field, for the role filter [{bundled_hint}, or your own id; blank to skip]"',
        '""',
    ),
    ("prompt", '"Role families in your field (comma separated ids)"', None),
    ("prompt", 'f"Title words for {family_id} (comma separated)"', None),
    ("prompt", '"Title words that rule a posting out (comma separated, blank for none)"', '""'),
    ("prompt", '"Companies: [1] Starter set  [2] Search registry  [3] Paste slugs/URLs"', '"1"'),
    ("prompt", '"Search registry"', None),
    ("confirm", 'f"Watch {h.name} ({h.provider}:{h.slug}{detail})?"', "True"),
    ("prompt", '"Paste slugs or board URLs (comma/newline separated)"', None),
    ("prompt", '"Profile text (paste resume text or a short profile)"', None),
    ("prompt", '"Target titles (comma separated, blank for none)"', '""'),
    ("prompt", '"Exclude titles (comma separated, blank for none)"', '""'),
    ("prompt", '"Locations (comma separated, blank for none)"', '""'),
    ("confirm", '"Remote only?"', "False"),
    # Task 11: the catalog-driven eligibility prompts. Two prompt call sites plus one confirm
    # cover every family, so this count stays constant as the catalog grows (D-P2-8); the
    # `field_of_study` prompt below is a single catalog-scalar, likewise constant as its
    # vocabulary grows.
    # The policy default is the NAME family.default_policy, so no user value is pinned here.
    ("confirm", '"Set up eligibility checks now?"', "False"),
    ("prompt", 'f"Your field of study [{study_hint}]"', '""'),
    ("prompt", 'f"{family.question} [{field_spec.name}: {choice_hint}]"', '""'),
    ("prompt", 'f"How should {family.label} affect your results?"', "family.default_policy"),
)
