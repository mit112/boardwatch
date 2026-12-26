"""Public read paths into the eligibility ledger (A6).

current_verdicts replaces the private _current_verdicts that used to live in
cli/top_cmd.py. Unlike that helper it is NOT open-only: the caller supplies the
posting version ids it cares about (obtained from current_posting_versions), so a
closed posting's current version is eligible for a verdict lookup, which is what an
export of closed tracked postings needs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import Connection, and_, func, or_, select, text
from sqlalchemy.sql.elements import ColumnElement

from boardwatch.eligibility.catalog import RulesCatalog
from boardwatch.eligibility.engine import current_evaluations
from boardwatch.eligibility.facts import Facts
from boardwatch.eligibility.final_gate import (
    GATE_VERSION_PREFIX,
    gate_engine_version,
    gate_facts_key,
)
from boardwatch.eligibility.oracle import UNWANTED_KIND, is_allowed_reason
from boardwatch.rank.title_band import entry_tier_for
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.quarantine_queries import held_version_ids
from boardwatch.store.tables import (
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_requirements,
    posting_versions,
    postings,
)


def current_evaluations_chunked(
    conn: Connection,
    posting_version_ids: list[int],
    profile_hash: str,
    rules_hash: str,
) -> dict[int, tuple[int, str]]:
    """`engine.current_evaluations`, safe for a list longer than SQLite's parameter cap.

    Use this, never the engine's function directly, wherever the id list is sized by the
    corpus. Every such caller passes the current version of every OPEN posting, and that list
    crossed `SQLITE_LIMIT_VARIABLE_NUMBER` (32766) on 2026-08-23 at 32,771 open postings: the
    funnel write hit it first and swallowed `too many SQL variables` into a printed warning,
    then the ranker hit it and took the run down. The corpus only grows, so it was permanent.

    It lives HERE rather than inside `engine.py` deliberately. `engine.py` is a digested
    module (`engine.digested_modules`), so batching the read in place would move
    `engine_version` — re-keying every verdict in the corpus and, through
    `pipeline.policy.run_policy_version`, every permanent ledger stamp, so every `skipped` row
    reads as stale and owes a manual `ledger reopen --stale` review. All of that for a change
    that cannot alter a single verdict.

    Chunk-then-merge is exact: the engine's read is a per-posting-version lookup with no
    aggregate, so the union over chunks is the un-chunked result.

    **A withheld version has no current evaluation (T458).** One stored before the body check
    learned to recognise its text was read from that same text, so serving it could hide a real
    job. Every deterministic read comes through here and every gate read through
    `_latest_gate_rows`, which drops them too; the rows themselves stay for audit.
    """
    out: dict[int, tuple[int, str]] = {}
    for chunk in id_chunks(posting_version_ids):
        held = held_version_ids(conn, chunk)
        readable = [vid for vid in chunk if vid not in held]
        out.update(current_evaluations(conn, readable, profile_hash, rules_hash))
    return out


#: Above this many ids the map scans `posting_versions`' smallest index once instead of asking per
#: chunk. A chunk's lookups go through the primary key, whose row holds the whole body, at a disk
#: page per version: ~95 s per call over the open corpus against about a second for the scan.
#: The ids go in as one JSON array and are tested inside SQLite during the scan, so only the
#: wanted rows reach Python: 1.0 s to 0.08 s for 20,000 ids over 1.56M versions (T379).
_REVERSE_MAP_SCAN_ABOVE = 5000


def _posting_by_version(conn: Connection, posting_version_ids: list[int]) -> dict[int, int]:
    """posting_version_id -> posting_id, chunked past the bound-parameter cap.

    Shared by both public reads below, which each need the same mapping to key their result
    by posting rather than by version.
    """
    if len(posting_version_ids) > _REVERSE_MAP_SCAN_ABOVE:
        # `INDEXED BY`: with the id set as a subquery the planner would otherwise look each id up
        # by primary key, which is the per-version body read the threshold exists to avoid.
        return {
            int(row.id): int(row.posting_id)
            for row in conn.execute(
                text(
                    "SELECT id, posting_id FROM posting_versions"
                    " INDEXED BY ix_posting_versions_posting_captured"
                    " WHERE id IN (SELECT value FROM json_each(:ids))"
                ),
                {"ids": json.dumps([int(i) for i in posting_version_ids])},
            )
        }
    out: dict[int, int] = {}
    for chunk in id_chunks(posting_version_ids):
        rows = conn.execute(
            select(posting_versions.c.id, posting_versions.c.posting_id).where(
                posting_versions.c.id.in_(chunk)
            )
        ).all()
        out.update({int(row.id): int(row.posting_id) for row in rows})
    return out


def current_verdicts(
    conn: Connection,
    posting_version_ids: list[int],
    profile_hash: str | None,
    rules_hash: str | None,
) -> dict[int, str | None]:
    """posting_id -> the CURRENT profile's verdict for its current version, or None.

    The caller controls the posting scope via posting_version_ids (the current
    versions from current_posting_versions), so this read is not restricted to open
    postings. Keyed on the identity the run already computed, so a corrected fact or
    policy is reflected the moment its re-evaluation lands, never a leftover verdict
    from an old profile. Returns {} when either hash is None, which is what the
    preflight reports for a store with no profile.
    """
    if profile_hash is None or rules_hash is None:
        return {}
    if not posting_version_ids:
        return {}
    evals = current_evaluations_chunked(conn, posting_version_ids, profile_hash, rules_hash)
    version_to_posting = _posting_by_version(conn, posting_version_ids)
    return {
        version_to_posting[vid]: (evals.get(vid) or (None, None))[1]
        for vid in posting_version_ids
        if vid in version_to_posting
    }


#: Rule-id prefixes whose ABSTAIN means a blocking rule could not be decided at all. Matched on the
#: `family:` prefix rather than by listing rule ids, so a new pattern in either family is covered
#: the day it ships — the opposite of a closed catalog, and correct here: this asks which FAMILY
#: the rule belongs to, and the families are the closed set.
HARD_FAMILIES = ("work_auth:", "clearance:")

#: The family whose bar the candidate may simply not clear. `unmet` counts alongside `unknown`:
#: both mean the requirement is not confirmed satisfied, which is the question the lane asks.
EXPERIENCE_FAMILY = "experience_years:"


class RequirementFlags(NamedTuple):
    """Three booleans plus a years bar summarising one posting's current requirement rows.

    A summary, not the rows: the lane decision needs to know only whether a requirement of each
    kind EXISTS, and carrying the rows would invite a second, differently filtered opinion
    downstream.

    The third flag does not ask a stronger version of the first two — it asks a DIFFERENT
    question, and that is why it is its own field rather than a widening of either. The two
    `*_unconfirmed` flags ask which kind of requirement the engine left unresolved, so both
    presuppose a row; `no_requirement_rows` asks whether the extractor produced a row at all.
    They are mutually exclusive by construction: all three come from the one query below, so a
    posting with no rows cannot carry an unconfirmed one.
    """

    #: A REQUIRED `experience_years` row resolved `unmet` or `unknown` — a bar not confirmed met.
    experience_unconfirmed: bool = False
    #: A REQUIRED `work_auth`/`clearance` row resolved `unknown` — a blocking rule that ABSTAINED.
    #: `unmet` is deliberately NOT folded in: an unmet hard rule makes the verdict `ineligible`,
    #: which has its own drain, and counting it here would relabel that lead's hold.
    eligibility_unconfirmed: bool = False
    #: The current evaluation produced NO requirement row: no family matched anything in the body,
    #: of any disposition and any requiredness. Neither filter the two flags above apply is applied
    #: here — a `met` row and a `preferred` row both mean the catalog read the JD and reached a
    #: disposition, which is the whole of the question — so a row of ANY shape clears it.
    no_requirement_rows: bool = False
    #: The LARGEST whole number of years asked by a REQUIRED `experience_years` row whose
    #: disposition is `unmet`, or None when there is none. A `preferred`, `met` or `unknown` row
    #: never sets it (an unknown bar may be waived), and neither does a row stated in MONTHS.
    years_asked: int | None = None


#: The all-False summary, as ONE immutable value. Callers use it as the default for a posting with
#: no current evaluation, and as an argument default — which `RequirementFlags()` cannot be, since a
#: call in a default is flagged even when the type is immutable.
#:
#: Every field is a claim about an evaluation, so the all-False/None value asserts NONE of them:
#: not "this posting has requirement rows", but "nothing is known about its requirements". That is
#: exactly right for a posting with no current evaluation, which is the case it defaults for — and
#: it is why the lane routes that case on the `None` verdict arriving from the same read rather
#: than on `no_requirement_rows`, which would make an absence indistinguishable from a measured
#: False.
NO_REQUIREMENT_FLAGS = RequirementFlags()

#: The whole-string years-bar forms read from a row: the two UNMET rationale wordings
#: `resolve._resolve_experience_years` writes (`1 < 10`, `1 total < 6 scoped to a skill`), and the
#: `total_years_minimum` requirement_text template (`At least 10 years of total experience`).
#: Anchored, so a fractional bar, a months wording or anything unrecognised gives None, never a
#: guess.
_YEARS_BAR = re.compile(
    r"^(?:-?\d+ (?:total )?< (?P<rationale>\d+)(?: scoped to a skill)?"
    r"|At least (?P<text>\d+) years of total experience)$"
)


def _years_asked(requirement_text: str | None, rationale: str | None) -> int | None:
    """The whole years bar from one `unmet` required `experience_years` row, or None.

    Rows stated in months are excluded FIRST: `resolve._bar` converts a whole-month bar into the
    same `N` the years patterns write (`48 months` stored as `1 < 4`), so the rationale alone
    cannot tell the unit apart; the stored requirement_text names it (`months`).
    """
    text = requirement_text or ""
    if "month" in text.casefold():
        return None
    match = _YEARS_BAR.match(rationale or "") or _YEARS_BAR.match(text)
    if match is None:
        return None
    bar = match.group("rationale") or match.group("text")
    return int(bar) if bar is not None else None


def current_check_counts(
    conn: Connection,
    posting_version_ids: list[int],
    profile_hash: str | None,
    rules_hash: str | None,
) -> dict[int, tuple[int, int]]:
    """posting_id -> (requirements met, requirements not met or not known), CURRENT evaluation,
    whatever their family or requiredness: the rows the job's own page lists, so a filter over the
    list agrees with it. (0, 0) means it was read and named none; an absent posting was not read.
    Display only. No lane, rank or verdict reads it."""
    if profile_hash is None or rules_hash is None or not posting_version_ids:
        return {}
    evals = current_evaluations_chunked(conn, posting_version_ids, profile_hash, rules_hash)
    is_met = eligibility_requirements.c.disposition == "met"
    counts: dict[int, tuple[int, int]] = {}
    for chunk in id_chunks([eval_id for eval_id, _ in evals.values()]):
        for eval_id, met, total in conn.execute(
            select(
                eligibility_requirements.c.evaluation_id,
                func.count().filter(is_met),
                func.count(),
            )
            .where(eligibility_requirements.c.evaluation_id.in_(chunk))
            .group_by(eligibility_requirements.c.evaluation_id)
        ):
            counts[int(eval_id)] = (int(met), int(total) - int(met))
    version_to_posting = _posting_by_version(conn, posting_version_ids)
    return {
        version_to_posting[vid]: counts.get(eval_id, (0, 0))
        for vid, (eval_id, _) in evals.items()
        if vid in version_to_posting
    }


def current_requirement_flags(
    conn: Connection,
    posting_version_ids: list[int],
    profile_hash: str | None,
    rules_hash: str | None,
) -> dict[int, RequirementFlags]:
    """posting_id -> what its CURRENT evaluation's requirement rows say about the delivery lane.

    Scoped exactly like `current_verdicts` — same identity, same version list, same read of
    `current_evaluations_chunked` — so a caller that takes both gets a verdict and a summary from
    the SAME evaluation. That is the whole point: the delivery lane reads them together, and a
    summary drawn from a different evaluation than the verdict beside it could hold a lead for a
    requirement the verdict had already resolved.

    A posting with no current evaluation is absent from the result, exactly as it is absent from
    `current_verdicts`; the caller's `.get(...)` default supplies the all-False summary, which is
    the old behaviour. That case is NOT `no_requirement_rows`: see `NO_REQUIREMENT_FLAGS`.
    """
    if profile_hash is None or rules_hash is None or not posting_version_ids:
        return {}
    evals = current_evaluations_chunked(conn, posting_version_ids, profile_hash, rules_hash)
    version_by_eval = {eval_id: vid for vid, (eval_id, _) in evals.items()}
    flags: dict[int, tuple[bool, bool, int | None]] = {}
    # Evaluations that produced at least one row, so the zero-row set is the rest of the
    # evaluations THIS read already found. Derived from the same rows as the two flags rather
    # than from a second `NOT EXISTS` query, which would be a differently scoped opinion about
    # the same evaluation -- the drift this whole function exists to prevent.
    with_rows: set[int] = set()
    for chunk in id_chunks(list(version_by_eval)):
        rows = conn.execute(
            select(
                eligibility_requirements.c.evaluation_id,
                eligibility_requirements.c.rule_id,
                eligibility_requirements.c.disposition,
                eligibility_requirements.c.requiredness,
                eligibility_requirements.c.requirement_text,
                eligibility_requirements.c.rationale,
            ).where(eligibility_requirements.c.evaluation_id.in_(chunk))
        ).all()
        for row in rows:
            with_rows.add(int(row.evaluation_id))
            rule_id, disposition = row.rule_id, str(row.disposition)
            if not rule_id:
                continue
            # Both filters are applied HERE rather than in the where-clause, because the zero-row
            # question needs every row and these two questions need a subset of them. One read,
            # three answers: a narrowed query would have to be a second one, differently scoped.
            #
            # `engine.blocking` counts a row only when it is `required` AND its family is a
            # blocker, so a `preferred`/`bonus` row can never make a verdict `ineligible` or
            # `uncertain`. Holding a lead for one would be a hold on a requirement that cannot
            # block -- 2,790 rows on the live store, `clearance_preferred` the bulk of them.
            # Severity is the other half of that test and is NOT stored per row (it comes from
            # the caller's policy), so it is not filtered here; under a policy that demotes one
            # of these families the flag can still be set for a row that no longer blocks.
            # That is reachable only once an `eligible` verdict is subject to these gates,
            # which it is not today.
            if str(row.requiredness) != "required" or disposition not in ("unmet", "unknown"):
                continue
            experience = rule_id.startswith(EXPERIENCE_FAMILY)
            eligibility = disposition == "unknown" and rule_id.startswith(HARD_FAMILIES)
            # Only a row that sets a flag creates an entry. An unconfirmed row from ANY other
            # family -- `degree`, `internship`, `contract_not_fte` -- decides nothing here;
            # entering it would carry ~2k all-False summaries that read exactly like the absent
            # default while costing a dict entry each.
            if not (experience or eligibility):
                continue
            eval_id = int(row.evaluation_id)
            was_experience, was_eligibility, years_asked = flags.get(eval_id, (False, False, None))
            if experience and disposition == "unmet":
                bar = _years_asked(row.requirement_text, row.rationale)
                if bar is not None and (years_asked is None or bar > years_asked):
                    years_asked = bar
            flags[eval_id] = (
                was_experience or experience,
                was_eligibility or eligibility,
                years_asked,
            )
    version_to_posting = _posting_by_version(conn, posting_version_ids)
    out: dict[int, RequirementFlags] = {}
    for eval_id, (experience, eligibility, years_asked) in flags.items():
        vid = version_by_eval[eval_id]
        posting_id = version_to_posting.get(vid)
        if posting_id is not None:
            out[posting_id] = RequirementFlags(
                experience_unconfirmed=experience,
                eligibility_unconfirmed=eligibility,
                years_asked=years_asked,
            )
    # A zero-row evaluation sets no flag above, so it would otherwise be absent -- and absent
    # means "nothing is known about its requirements", which is the one thing that IS known here:
    # the catalog read the body and matched nothing. A posting whose rows are all decided stays
    # absent, because for that one the all-False default is the true summary.
    for eval_id, vid in version_by_eval.items():
        posting_id = version_to_posting.get(vid)
        if eval_id not in with_rows and posting_id is not None:
            out[posting_id] = RequirementFlags(no_requirement_rows=True)
    return out


def current_gate_seniority(
    conn: Connection, posting_version_ids: list[int], facts: Facts | None, *, model: str,
    target_band: str,
) -> dict[int, str]:
    """posting_id -> the LATEST final-gate `seniority_fit` reading, in {yes, no, unclear}.

    **Keyed on what the reading depends on, not on the row identity (T152).** The judge is asked
    whether this body fits the profile's target band for a candidate with these years, under a
    fixed all-blocker policy, so its answer is a function of the body, the candidate's
    `total_years_experience`, the band, the gate prompt/policy and the model. A reading is found
    for `(posting_version_id, years, target_band, model, EXACT gate engine_version)`:

    - `rules_hash` and the rest of `profile_hash` are NOT in it. The prompt names no catalog
      vocabulary, so a regex edit to `rules.yaml` cannot change whether a body reads senior, and
      scoping on it released every stored hold on each catalog re-key (D-537).
    - `model` IS, as the freshness read's narrowing is (T108): a different model is a different
      judge. `model IS NULL` never matches, so a verdict applied through `eligibility gate apply`
      — which names no judge — holds nothing here.
    - `target_band` IS (T188b): the question is asked against it, and under `any` it is not
      asked at all, so a reading taken under another band — or one that recorded none — is not
      a reading of this question.
    - `engine_version` is EXACT, not the display prefix: a `p5-oracle-1` row predates the
      seniority question entirely.
    - `effort` is deliberately NOT in it. A level is a calibration of the same judge, not a
      different one: the owner's ruling (T155) is that a level change RE-JUDGES the standing
      queue through the T113 refresh, not that the old level's readings go blind meanwhile.
      Unlike this read, `current_gate_verdicts` — `delivered_unapplied`'s gate read — DOES key
      on `effort` since T162 (with a legacy exception for a row that recorded none): that lane
      VALUE has to serve the same row freshness thinks is current, or a level switch-back can
      leave it serving a newer, contrary verdict forever. A seniority READING has no such
      freshness counterpart to agree with, so it keeps the T155 shape.

    A row written before `years` was recorded counts only if its `facts_key` equals the current
    `gate_facts_key(facts)` (and model and exact engine_version match). `facts_key` digests the
    whole fact payload, years included, so that is strictly NARROWER than the new key — it can
    only find a row the new key would also accept — and it keeps the standing holds the D-548
    re-judge wrote without resurrecting any other judge's.

    **Absent reads `"unclear"`, never `"no"`.** A verdict recorded before the field existed, a
    gate judged under `p5-oracle-1`, a judge that omitted it, and a malformed value all arrive
    here the same way, and a lead must never be withheld because a reading is MISSING — that is
    the fail-open direction a body-seniority hold is owed, and the direction the keystone's
    abstain rule points in. `facts` is `None` when there is no profile, and nothing is found.
    """
    levels = _gate_levels(conn, posting_version_ids, facts, model=model, target_band=target_band)
    return {pid: value for pid, (value, _) in levels.items()}


def _gate_levels(
    conn: Connection, posting_version_ids: list[int], facts: Facts | None, *, model: str,
    target_band: str,
) -> dict[int, tuple[str, object]]:
    """`current_gate_seniority`'s reading per posting, with the second read's ground beside it."""
    if facts is None or not posting_version_ids:
        return {}
    raw = eligibility_evaluations.c.raw_output_json
    # `json_type` rather than `json_extract`: the latter reads an absent key and a JSON null alike,
    # and a row that recorded "no years in the profile" (null) must not read as a legacy row.
    recorded = func.json_type(raw, "$.years").is_not(None)
    years = facts.total_years_experience
    same_years = (
        func.json_type(raw, "$.years") == "null"
        if years is None
        else func.json_extract(raw, "$.years") == years
    )
    scope: list[ColumnElement[bool]] = [
        eligibility_evaluations.c.engine_kind == "llm",
        eligibility_evaluations.c.engine_version == gate_engine_version(),
        eligibility_evaluations.c.model == model,
        func.json_extract(raw, "$.target_band") == target_band,
        or_(
            and_(recorded, same_years),
            and_(~recorded, func.json_extract(raw, "$.facts_key") == gate_facts_key(facts)),
        ),
    ]
    readings: dict[int, tuple[str, object]] = {}
    for posting_id, (_, raw_output) in _latest_gate_rows(conn, posting_version_ids, scope).items():
        gate = raw_output.get("gate_verdict") if isinstance(raw_output, dict) else None
        gate = gate if isinstance(gate, dict) else {}
        value = gate.get("seniority_fit")
        readings[posting_id] = (
            str(value) if value in {"yes", "no", "unclear"} else "unclear",
            gate.get("second_read_ground"),
        )
    return readings


def current_level_readings(
    conn: Connection, posting_version_ids: list[int], facts: Facts | None, *, model: str,
    target_band: str, config_dir: Path,
) -> dict[int, str]:
    """`current_gate_seniority`, with a `no` read as `unclear` where the ad itself says it takes
    someone starting out (`FieldTier.asks_for_entry`, T475).

    The one read for everything that orders or holds a lead by its level: the ranker, the slate
    cut, the run's lane split and the standing queue, so they cannot disagree about a released
    lead (D-332). `unclear` and not `yes`: the judge did not say the job fits, so nothing may
    count it as cleared. The stored reading is not touched, and the other holds still apply.

    A `no` for the KIND of work is not about the level, so an ad that takes beginners does not
    release it (T531): a junior penetration tester is still one.
    """
    levels = _gate_levels(conn, posting_version_ids, facts, model=model, target_band=target_band)
    readings = {pid: value for pid, (value, _) in levels.items()}
    above = {pid for pid, level in levels.items() if level[0] == "no" and level[1] != UNWANTED_KIND}
    entry_tier = entry_tier_for(config_dir, target_band) if above else None
    if entry_tier is None:
        return readings
    by_version = _posting_by_version(conn, posting_version_ids)
    for chunk in id_chunks([vid for vid, pid in by_version.items() if pid in above]):
        for row in conn.execute(
            select(posting_versions.c.posting_id, posting_versions.c.body_text, postings.c.title)
            .join(postings, postings.c.id == posting_versions.c.posting_id)
            .where(posting_versions.c.id.in_(chunk))
        ):
            if entry_tier.asks_for_entry(row.title, row.body_text):
                readings[int(row.posting_id)] = "unclear"
    return readings


def _judge_inputs(facts: Facts, model: str, target_band: str) -> list[ColumnElement[bool]]:
    """The row filter for "a final-gate verdict reached on these inputs" (T161).

    The judge is sent the frozen body and `facts_payload(facts)` under a fixed all-blocker policy
    (D-461), by one model, under one prompt and policy. So a stored verdict is found for exactly
    `(posting_version_id, facts_key == gate_facts_key(facts), model, EXACT gate_engine_version())`;
    the version list is the caller's. `engine_kind == 'llm'` keeps the deterministic lane out and
    the exact version keeps the advisory `llm:` lane out with it. A legacy row matches nothing:
    `model IS NULL` never equals a model, and a row with no `$.facts_key` never equals a key.

    `target_band` is the profile's `target_seniority_band`, which the prompt is asked against
    (T188b; `final_gate.record_gate_verdict`'s note): a row judged under another band, or one
    that recorded none, is not a verdict on these inputs.
    """
    raw = eligibility_evaluations.c.raw_output_json
    return [
        eligibility_evaluations.c.engine_kind == "llm",
        eligibility_evaluations.c.engine_version == gate_engine_version(),
        eligibility_evaluations.c.model == model,
        func.json_extract(raw, "$.facts_key") == gate_facts_key(facts),
        func.json_extract(raw, "$.target_band") == target_band,
    ]


def _latest_gate_rows(
    conn: Connection, posting_version_ids: list[int], scope: list[ColumnElement[bool]]
) -> dict[int, tuple[str, object]]:
    """posting_id -> (verdict, raw_output_json) of the newest gate row per version under `scope`.

    The gate lane has no unique index; max(id) per posting_version means the most recent write
    wins (a re-judge overrides), which is the intended semantics. Every narrowing in `scope` sits
    INSIDE the max(id) subquery, so it filters before "latest" is picked rather than after: a lead
    whose newest row was reached on other inputs still hits an older row that matches, which is
    the right answer — that verdict was reached on these exact inputs, by this exact judge.

    Chunked past SQLite's bound-parameter cap, which the open corpus crossed on 2026-08-23 (see
    current_evaluations_chunked). Sound because the chunked column IS the group key: every
    posting_version's rows fall in exactly one chunk, so max(id) per posting_version is the same
    answer chunked or whole.

    A withheld version is left out, for the reason `current_evaluations_chunked` gives.
    """
    by_version: dict[int, tuple[str, object]] = {}
    for chunk in id_chunks(posting_version_ids):
        held = held_version_ids(conn, chunk)
        latest = (
            select(eligibility_inputs.c.posting_version_id,
                   func.max(eligibility_evaluations.c.id).label("eid"))
            .join(eligibility_inputs, eligibility_evaluations.c.input_id == eligibility_inputs.c.id)
            .where(
                eligibility_inputs.c.posting_version_id.in_([v for v in chunk if v not in held]),
                *scope,
            )
            .group_by(eligibility_inputs.c.posting_version_id)
            .subquery()
        )
        rows = conn.execute(
            select(
                eligibility_inputs.c.posting_version_id,
                eligibility_evaluations.c.verdict,
                eligibility_evaluations.c.raw_output_json,
            )
            .join(latest, eligibility_evaluations.c.id == latest.c.eid)
            .join(eligibility_inputs, eligibility_evaluations.c.input_id == eligibility_inputs.c.id)
        ).all()
        by_version.update(
            {int(r.posting_version_id): (str(r.verdict), r.raw_output_json) for r in rows}
        )
    v2p = _posting_by_version(conn, posting_version_ids)
    return {v2p[vid]: row for vid, row in by_version.items() if vid in v2p}


def current_gate_verdicts(
    conn: Connection, posting_version_ids: list[int], facts: Facts | None,
    catalog: RulesCatalog, *, model: str, effort: str, target_band: str,
) -> dict[int, str | None]:
    """posting_id -> the final gate's verdict on its current version, keyed on the JUDGE'S INPUTS.

    The gate lane's one VALUE read. The delivery queue's list and detail pane
    (`store.delivery_queries`), the run's pre-tailor lane split (`pipeline.runner._lead_lanes`) and
    the ranker's tier and `ineligible` hide (`cli.top_cmd`) all read the verdict here, so a lead's
    folder, its pane, whether it is tailored and whether it is ranked cannot disagree about it.

    **Keyed on what the verdict depends on, not on the row identity (T161)** — the shape
    `current_gate_seniority` already has (T152), with `facts_key` in place of `years` because a
    verdict depends on every fact the judge was sent. A verdict is found for
    `(posting_version_id, facts_key, model, EXACT gate engine_version)`:

    - `rules_hash` and `profile_hash` are NOT in it. The judge is never sent the catalog: the
      prompt names the seven families in its own fixed text, which `gate_engine_version()`
      versions, and the request's `reason_catalog` never reaches the daily judge's prompt
      (`gate_judge._prompt`). `profile_hash` folds in policy severities and the declared-field
      subset, and the judge sees neither — it sees every fact, under an all-blocker policy.
      Scoping on them darkened every standing verdict on each rules-only re-key (833 of 970
      standing leads read one before D-555's batch, 0 after it) and RELEASED every judge
      `ineligible` hold with them (D-537). The owner's ruling (2026-09-23) keeps the holds too, so
      all three verdicts are keyed alike.
    - `facts_key` IS: it digests the exact fact payload the judge was sent (T99), so a changed
      fact finds nothing until the lead is re-judged — including under a policy that `ignore`s the
      fact's family, where `profile_hash` would not have moved.
    - `model` IS: a different model is a different judge (T108; D-537's 11.2% floor). `model IS
      NULL` never matches, so a verdict applied through `eligibility gate apply` — which names no
      judge — holds and releases nothing here, exactly as in `current_gate_seniority`.
    - `engine_version` is EXACT, not the `final_gate:` display prefix: the prompt and policy are
      what the judge was asked, and a bump to either is by design a question every lead has to be
      asked again (`oracle.POLICY_VERSION`'s note). Until the T113 refresh re-judges a lead, a bump
      leaves it with no verdict — its lane falls back as for an unjudged lead.
    - `effort` **IS, since T162, with one exception.** A row whose recorded `$.effort` names a
      level narrows the same way `model` does — INSIDE `max(id)`, so a lead whose absolute-newest
      row was judged at another level still hits an OLDER row this level reached. A row that
      recorded NO level (every row before T155, and every `eligibility gate apply` row) matches
      ANY configured level, exactly as before T162: it would otherwise darken the standing apply
      lane the moment `gate.effort` gained a value, ahead of the T113 refresh ever reaching those
      947 rows. Before T162 this read ignored `effort` outright, which is the switch-back leak: a
      level flip left an OLDER, matching-level row "already judged" under `fresh_gate_verdicts`
      while THIS read kept serving whatever row was absolute-newest regardless of its level — a
      stale contrary verdict served forever once a level was flipped and flipped back. Narrowing
      here, the same way `model` already does, is what makes this read and the freshness read
      agree again on a switch-back.

    **The verdict's one catalog dependence is applied HERE, at read time.** A stored `ineligible`
    whose recorded reason (`raw_output_json.$.gate_verdict.reason`) is not a family of the CURRENT
    `catalog` reads `uncertain` — `oracle.is_allowed_reason`, the very test `accept_oracle_verdict`
    applied when the row was written, so the downgrade is the one a re-judge would make, in the
    fail-open direction. A family removal is the only catalog change that can invalidate a stored
    verdict; a family ADDITION invalidates nothing, because the stored `ineligible`s were accepted
    under a subset. `eligible` and `uncertain` never read the catalog.

    `facts` is `None` when there is no profile, and nothing is found: every reader fails open.
    """
    if facts is None or not posting_version_ids:
        return {}
    scope = [
        *_judge_inputs(facts, model, target_band),
        or_(
            func.json_extract(eligibility_evaluations.c.raw_output_json, "$.effort") == effort,
            func.json_extract(eligibility_evaluations.c.raw_output_json, "$.effort").is_(None),
        ),
    ]
    out: dict[int, str | None] = {}
    for posting_id, (verdict, raw) in _latest_gate_rows(conn, posting_version_ids, scope).items():
        gate = raw.get("gate_verdict") if isinstance(raw, dict) else None
        reason = gate.get("reason") if isinstance(gate, dict) else None
        if verdict == "ineligible" and not (
            isinstance(reason, str) and is_allowed_reason(reason, catalog)
        ):
            verdict = "uncertain"
        out[posting_id] = verdict
    return out


def newest_gate_verdicts(conn: Connection, posting_ids: list[int]) -> dict[int, str]:
    """posting_id -> the stored verdict of the newest final-gate row over ALL of its versions,
    under ANY key: any facts key, model, level or gate policy version (T195). Not a lane read — no
    lane may serve a verdict reached on other inputs, or on a body the posting no longer carries.
    Its one caller, `gate_judge._stale`, reads it to put a RELEASED hold at the front of the
    refresh: an off-key `ineligible` the lane no longer holds on, and one a body revision left on a
    superseded version (T225). The `final_gate:` prefix keeps the deterministic and advisory `llm:`
    lanes out. Chunked like `_latest_gate_rows`, and sound for the same reason: the chunked column
    IS the group key.
    """
    out: dict[int, str] = {}
    for chunk in id_chunks(posting_ids):
        latest = (
            select(posting_versions.c.posting_id,
                   func.max(eligibility_evaluations.c.id).label("eid"))
            .join(eligibility_inputs, eligibility_evaluations.c.input_id == eligibility_inputs.c.id)
            .join(posting_versions,
                  posting_versions.c.id == eligibility_inputs.c.posting_version_id)
            .where(
                posting_versions.c.posting_id.in_(chunk),
                eligibility_evaluations.c.engine_kind == "llm",
                eligibility_evaluations.c.engine_version.startswith(
                    GATE_VERSION_PREFIX, autoescape=True
                ),
            )
            .group_by(posting_versions.c.posting_id)
            .subquery()
        )
        rows = conn.execute(
            select(latest.c.posting_id, eligibility_evaluations.c.verdict)
            .join(latest, eligibility_evaluations.c.id == latest.c.eid)
        ).all()
        out.update({int(r.posting_id): str(r.verdict) for r in rows})
    return out


def ever_gate_eligible(conn: Connection, posting_ids: list[int]) -> set[int]:
    """The posting ids with ANY final-gate `eligible` row, over any of their versions, under any
    key. Not a lane read, for `newest_gate_verdicts`' reason. Its one caller, `gate_judge`'s
    backlog, sends these first: a judge cleared each once, and a re-key stranded the reading."""
    out: set[int] = set()
    for chunk in id_chunks(posting_ids):
        rows = conn.execute(
            select(posting_versions.c.posting_id)
            .join(eligibility_inputs,
                  posting_versions.c.id == eligibility_inputs.c.posting_version_id)
            .join(eligibility_evaluations,
                  eligibility_evaluations.c.input_id == eligibility_inputs.c.id)
            .where(
                posting_versions.c.posting_id.in_(chunk),
                eligibility_evaluations.c.engine_kind == "llm",
                eligibility_evaluations.c.engine_version.startswith(
                    GATE_VERSION_PREFIX, autoescape=True
                ),
                eligibility_evaluations.c.verdict == "eligible",
            )
            .distinct()
        ).all()
        out.update(int(r.posting_id) for r in rows)
    return out


def gate_judge_identity(
    facts: Facts, *, model: str, effort: str, target_band: str
) -> list[ColumnElement[bool]]:
    """The row filter for "read by THIS judge, at THIS level, on these exact inputs": the
    freshness key `fresh_gate_verdicts` applies, as a public scope so a reader of the judge's
    own readings (T366's value model) selects exactly the rows the gate counts as current."""
    return [
        *_judge_inputs(facts, model, target_band),
        func.json_extract(eligibility_evaluations.c.raw_output_json, "$.effort") == effort,
    ]


def fresh_gate_verdicts(
    conn: Connection, posting_version_ids: list[int], facts: Facts, *, model: str, effort: str,
    target_band: str,
) -> dict[int, str | None]:
    """posting_id -> its gate verdict when THIS judge, at THIS level, already answered these
    exact inputs: the never-re-judge filter (D-477 pt 5). `gate_judge._current_gate_rows` is its
    one caller, so `run_gate_stage`'s skip and `run_gate_refresh`'s count cannot drift apart.

    **`current_gate_verdicts`' key plus exactly one narrowing, `effort` (T155)**, and no identity
    (T161, the second half of the owner's ruling). A rules-only re-key would send the judge
    byte-identical inputs, so it sends nothing: before T161 it made the refresh re-judge the whole
    standing queue at `gate.refresh_budget` per run and the daily gate re-send its whole slate
    (D-547's +8 min). Each remaining narrowing is a real re-judge trigger:

    - `facts_key` — the judge's request changed, even where `profile_hash` would not have (T99);
    - `model` — a switch of judge must reach the standing verdicts, not only new leads (T108). A
      row naming no model misses, and is re-judged once;
    - EXACT `engine_version` — "current" means current POLICY, or a bump to
      `oracle.POLICY_VERSION` can never reach a lead judged under the old one (D-512: 434 of 505
      apply-lane leads stranded on `p5-oracle-1`);
    - `effort` — `final_gate.gate_effort_key(settings.gate.effort)`, never the raw setting, whose
      `None` is a real level (the calibrated argv) rather than "no narrowing". A row counts only if
      its recorded `$.effort` equals it; a row that recorded none — every row before T155, and
      every row `eligibility gate apply` writes — matches no level, so a level change re-judges
      the standing queue through the T113 refresh.

    The values are the stored verdicts, without `current_gate_verdicts`' family downgrade: this
    read answers "already judged?", and the downgrade changes a value, never membership.
    """
    if not posting_version_ids:
        return {}
    scope = gate_judge_identity(facts, model=model, effort=effort, target_band=target_band)
    return {
        posting_id: verdict
        for posting_id, (verdict, _) in _latest_gate_rows(conn, posting_version_ids, scope).items()
    }
