"""Per-board transactional apply — the §3.5 status table, verbatim.

Exactly ONE transaction per BoardSnapshot (D16). A crash anywhere rolls the
whole board back: inventory, events, validators, and the scan row commit or
vanish together (state test h — the 304-trap regression).

Rules folded in:
- D23: every posting listed in a complete or partial snapshot has
  consecutive_missing reset to 0; increments happen only on complete. Its
  exception is an observation declaring `"liveness"` secondhand — a listing by
  something that never looked, which also withholds `death_strikes`,
  `last_seen_at` and the reopen.
- D25 persistence rule: every positive observation refreshes ALL
  provider-sourced mutable fields and raw_json regardless of content_hash;
  only a body-hash change emits `revised` (extraction is hash-keyed, so it
  stays current through metadata-only updates). Its ONE exception is a field
  the observation itself declared `secondhand` (D-414(a), `_refreshed_fields`),
  and a declared `body_text` additionally suppresses the revision itself, so an
  aggregator's rendering never becomes the version eligibility quotes.
- D22: http_cache is upserted from observed_validators inside this same
  transaction, for `complete` snapshots only; `unchanged`/`partial`/`failed`
  never touch it. `unchanged` writes exactly one board_scans row (D15).
- Plan deviation 8: a closed posting reappearing with a changed body emits
  both `reopened` and `revised`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from boardwatch.core.clock import utcnow
from boardwatch.core.models import BoardSnapshot, RawPosting, SecondhandField
from boardwatch.core.normalize import content_hash, normalize_title
from boardwatch.core.posting_identity import IdentityInputs, compute_identities
from boardwatch.store.db import write_connection
from boardwatch.store.events import append_event
from boardwatch.store.identity_queries import write_identities
from boardwatch.store.pending_details import drop_pending_not_listed, reconcile_pending
from boardwatch.store.posting_blobs import insert_posting, update_posting
from boardwatch.store.queries import open_as_filter
from boardwatch.store.sources import record_version_source
from boardwatch.store.tables import (
    board_scans,
    board_windows,
    companies,
    http_cache,
    jobs,
    posting_blobs,
    posting_versions,
    postings,
)

CLOSE_AFTER_MISSES = 2  # not configurable (plan Conventions)


@dataclass
class ApplyResult:
    status: str
    listed: int = 0
    new: int = 0
    revised: int = 0
    reopened: int = 0
    closed: int = 0
    #: A `complete` snapshot listing ZERO postings for a board that still holds open ones was
    #: refused as evidence of closure (`_empty_complete_is_evidence_of_nothing`). Reported so
    #: the guard is visible per board rather than being a silent no-op.
    empty_complete_guarded: bool = False


def apply_board(
    engine: Engine,
    snapshot: BoardSnapshot,
    company_id: int,
    run_id: int,
    scan_kind: str = "board",
    lane: str | None = None,
    pipeline_scan: bool = False,
    gate_key: str | None = None,
    watermark_at: datetime | None = None,
) -> ApplyResult:
    """Apply one board snapshot. `scan_kind` says which subsystem produced it (D-285), and `lane`
    which lane, when one did (T199).

    The default is not a hidden decision: every caller on the six-provider scan path genuinely
    IS a board scan, so `"board"` states that fact. A lane passes `"lane"` explicitly, which is
    what keeps `coverage_queries.load_board_coverage` from counting a company twice when a lane
    touches a board the scan already covered this run.

    Takes SQLite's write lock at BEGIN (D-475): `_apply_listed` reads the existing postings
    before it writes, and a DEFERRED transaction snapshots at that read, not at BEGIN, so a
    concurrent commit landing in between fails the later write with SQLITE_BUSY_SNAPSHOT in
    milliseconds -- the busy handler is never consulted, and no `busy_timeout` saves it (run 3
    lost a board this way). BEGIN IMMEDIATE trades that for queueing: a CLI write (`top`, `web`,
    `digest`...) arriving during one of the ~30 boards per run whose apply exceeds the 5 s
    `busy_timeout` now waits up to 5 s and then fails with `database is locked` on the CLI side.
    That is chosen: the interactive command loses, the unattended scan does not.

    `watermark_at` is passed for a board on a head-scan provider (T340/T348): the start of its run.
    A listing of it that drained moves the board's `board_windows` row to that instant here, in
    this transaction (`_advance_window`); nothing else does.
    """
    started_at = utcnow()
    with write_connection(engine) as conn, conn.begin():
        if snapshot.status == "failed":
            # With its counts: a board failed at its cap carries the provider's (T248), and so
            # does a board whose every detail failed (T252); every other failed snapshot has
            # none, so its coverage columns stay NULL. Its pending outcomes reconcile too
            # (T354 review): a failed board's records are real acquisition state — the
            # listing-age expiries ride on them even when nothing else did.
            reconcile_pending(conn, company_id, snapshot.pending_outcomes)
            _scan_row(
                conn, run_id, company_id, started_at, "failed", 0, snapshot.error,
                snapshot=snapshot, scan_kind=scan_kind, lane=lane,
                pipeline_scan=pipeline_scan,
            )
            return ApplyResult(status="failed")
        if snapshot.status == "unchanged":
            reconcile_pending(conn, company_id, snapshot.pending_outcomes)
            _scan_row(
                conn, run_id, company_id, started_at, "unchanged", 0, None,
                costs=snapshot, scan_kind=scan_kind, lane=lane,
                pipeline_scan=pipeline_scan,
            )
            return ApplyResult(status="unchanged")
        result = _apply_listed(conn, snapshot.postings, company_id, run_id, snapshot.url)
        result.status = snapshot.status
        if snapshot.status in ("complete", "partial", "head"):
            reconcile_pending(conn, company_id, snapshot.pending_outcomes)
        if snapshot.status in ("complete", "partial", "head"):  # `head` closes nothing (T340)
            _reset_listed_but_unrefreshed(
                conn, snapshot.postings, snapshot.listed_ids, company_id
            )
        if snapshot.status == "complete":
            if _empty_complete_is_evidence_of_nothing(conn, snapshot, company_id):
                # A `complete` snapshot listing ZERO postings for a board that currently holds
                # open ones. `CLOSE_AFTER_MISSES` is 2, so two of these in a row closed the whole
                # board — and the two most common causes are not closure at all: a provider
                # answering `200 {"jobs": []}` while it is degraded, and a tenant renaming its
                # board so the old slug still resolves and returns nothing. Treated as UNCHANGED:
                # no miss counted, so nothing walks toward closure on this evidence.
                #
                # ZERO ONLY, never a ratio, and that is the whole design. A ratio guard on a
                # legitimately shrinking board is a quarantine with no drain — the board never
                # comes back above the ratio, so its postings never close and nothing reopens
                # them. This one drains itself: the moment the board lists ONE posting again,
                # normal miss counting resumes on the very next scan.
                #
                # The validators are deliberately NOT persisted either. Caching the ETag of an
                # empty answer makes the next scan a 304, which is `unchanged`, which skips this
                # board's inventory entirely — the board would be frozen at empty for as long as
                # the provider kept serving the same validator.
                #
                # RESIDUAL, and its drain: a board that genuinely empties never lists again, so
                # its postings never take a miss. The liveness probe withholds them at delivery,
                # so the cost was store hygiene rather than a dead lead reaching the owner. The
                # fleet-level guard in the runner took the same trade. T334 (D-705) gave it an
                # exit that does not touch this guard: the scan row below records the fact
                # (`board_scans.empty_guarded`), and after `GUARD_DRAIN_NIGHTS` consecutive
                # guarded nights the death probe asks each open posting's own URL. A posting
                # closes only on that proof, never on this snapshot.
                result.empty_complete_guarded = True
            else:
                # The full-sweep pending drain rides the same verdict as closure
                # (T354 review): a guarded-empty board drains nothing.
                _reconcile_pending(conn, snapshot, company_id)
                result.closed = _process_missing(
                    conn, snapshot.postings, snapshot.listed_ids, company_id, run_id
                )
                _persist_validators(conn, snapshot, gate_key)
        _scan_row(
            conn, run_id, company_id, started_at, snapshot.status,
            len(snapshot.postings), snapshot.error, snapshot=snapshot, scan_kind=scan_kind,
            lane=lane, pipeline_scan=pipeline_scan,
            # Typed, at the guard's own site (T334): the death-probe drain counts consecutive
            # guarded scans from this column and never infers one from `postings_listed`.
            empty_guarded=result.empty_complete_guarded,
        )
        if watermark_at is not None and gate_key is not None:
            _advance_window(conn, snapshot, company_id, gate_key, watermark_at, result)
        return result


def _reconcile_pending(conn: Connection, snapshot: BoardSnapshot, company_id: int) -> None:
    """The full-sweep half of the pending-detail drain (T354): a record a COMPLETE listing
    no longer names drops here, having closed nothing — `_process_missing` owns closure and
    never sees a pending record, because it was never a posting."""
    drop_pending_not_listed(conn, company_id, snapshot.listed_ids)


def apply_refetched(
    engine: Engine, raw: RawPosting, company_id: int, source_url: str
) -> ApplyResult:
    """Apply ONE posting re-read from its own board by `postings refetch`, through the same
    `_apply_listed` a scan runs: a moved body appends a `revised` version, moves
    `content_hash` and rewrites the identity rows; `raw_json` and every provider-sourced field
    are replaced regardless (D25).

    NOT `apply_board`, for two schema facts. `board_scans.run_id` and `posting_events.run_id`
    are NOT NULL, and a refetch has no run: inventing one, or writing a `board_scans` row at all,
    would make `load_board_coverage` count a one-posting "scan" of the board. So there is no scan
    row and no events; `posting_versions.run_id` and `posting_version_sources.run_id` are
    nullable precisely so a non-run writer can still append a version with its provenance.

    A refetch is NOT A SIGHTING, and it says so the way any observation does: it declares
    `"liveness"` secondhand. A per-posting detail read is not a listing — a board can serve a
    delisted requisition's detail page — so `last_seen_at`, the miss counters and the reopen stay
    with the scan and the death probe that own them. That also keeps the reopen, which would need
    a `reopened` event, unreachable here.

    The caller must hand a posting the store already holds under `(company_id,
    provider_posting_id)`: this never inserts one.
    """
    declared = raw.model_copy(update={"secondhand": raw.secondhand | {"liveness"}})
    with write_connection(engine) as conn, conn.begin():
        held = conn.execute(
            select(postings.c.id).where(
                postings.c.company_id == company_id,
                postings.c.provider_posting_id == raw.provider_posting_id,
            )
        ).first()
        if held is None:
            raise ValueError(
                f"no stored posting {raw.provider_posting_id!r} at company {company_id}; "
                "a refetch never inserts"
            )
        return _apply_listed(conn, [declared], company_id, None, source_url)


def _apply_listed(
    conn: Connection,
    raw_postings: list[RawPosting],
    company_id: int,
    run_id: int | None,
    source_url: str,
) -> ApplyResult:
    now = utcnow()
    # A board may list one provider_posting_id more than once in a single snapshot — Workable
    # repeats a shortcode across location facets, and an aggregator may serve one posting twice.
    # `existing` is snapshotted once below and never updated in the loop, so a duplicate would
    # take the INSERT branch a second time and violate UNIQUE(company_id, provider_posting_id),
    # aborting the whole scan. Collapse to the first occurrence — the same guard the lanes apply
    # in their `_group_by_company`.
    seen_ids: set[str] = set()
    deduped: list[RawPosting] = []
    for raw in raw_postings:
        if raw.provider_posting_id in seen_ids:
            continue
        seen_ids.add(raw.provider_posting_id)
        deduped.append(raw)
    raw_postings = deduped
    result = ApplyResult(status="", listed=len(raw_postings))
    # The columns the loop below reads off a stored row, and no more. `select(postings)` carried
    # `body_text` and `raw_json` of every row of the board, closed history included, though the
    # body is needed only for the rows this snapshot lists (read by id where used) and the raw
    # payload never is. The two blobs are about 17 KB of a posting's 17.4 KB.
    existing = {
        row.provider_posting_id: row
        for row in conn.execute(
            select(
                postings.c.id, postings.c.provider_posting_id, postings.c.status,
                postings.c.content_hash, postings.c.title, postings.c.locations_json,
                postings.c.first_seen_at,
            ).where(postings.c.company_id == company_id)
        ).all()
    }
    # One query per board, for the `cross_host` identity component (P6 slice 2 §4).
    company_name = str(
        conn.execute(select(companies.c.name).where(companies.c.id == company_id)).scalar_one()
    )
    for raw in raw_postings:
        new_hash = content_hash(raw.body_text)
        row = existing.get(raw.provider_posting_id)
        if row is None:
            job_id = int(conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0])  # type: ignore[index]
            fields = _inserted_fields(raw, now)
            # T354: a healed pending detail inserts with the LISTING sightings the record
            # holds, never the detail read's time — a detail read is not a sighting
            # (`apply_refetched` already follows this rule). An ordinary observation has
            # no stored sighting and takes `now`, exactly as before.
            first_seen = raw._pending_first_seen_at or now
            last_seen = raw._pending_last_seen_at or now
            fields["last_seen_at"] = last_seen
            posting_id = insert_posting(
                conn,
                company_id=company_id,
                job_id=job_id,
                provider_posting_id=raw.provider_posting_id,
                first_seen_at=first_seen,
                status="open",
                consecutive_missing=0,
                content_hash=new_hash,
                body_text=raw.body_text,
                **fields,
            )
            vid = _insert_version(conn, posting_id, new_hash, raw.body_text, now, run_id, "new")
            record_version_source(
                conn, posting_version_id=vid, run_id=run_id, source_url=source_url,
                source_record_id=raw.provider_posting_id, observed_at=now, payload_hash=new_hash,
            )
            if run_id is not None:
                append_event(conn, posting_id, "new", run_id)
            _write_posting_identity(
                conn, raw, posting_id=posting_id, company_id=company_id,
                company_name=company_name, title=fields["title"],
                locations=fields["locations_json"],
                content_hash=new_hash, body_text=raw.body_text, first_seen_at=first_seen, now=now,
            )
            result.new += 1
            continue
        # D25: regardless of content_hash — minus whatever this observation declared secondhand.
        values: dict[str, Any] = _refreshed_fields(raw, now)
        # T354: a healed detail replaying off a stored listing sighting is not a sighting
        # of its own either — `last_seen_at` stays the listing's, never this read's.
        if "last_seen_at" in values and raw._pending_last_seen_at is not None:
            values["last_seen_at"] = raw._pending_last_seen_at
        # Everything below this line is what a SIGHTING does, and an observation that declared
        # `"liveness"` is not one — it re-listed a record it read out of a static local directory
        # (`lanes/jobapps.py`), so it has no more to say about whether the posting is still
        # served than yesterday's copy of the same file did. Reading the DECLARATION rather than
        # the lane name is the whole mechanism: a name is a string nobody can typecheck
        # (`SecondhandField`'s reason 3), and fidelity varies within one `collect()`.
        if "liveness" not in raw.secondhand:
            values["consecutive_missing"] = 0  # D23: reset on every positive observation
            # D-325, the same rule applied to the death probe's counter. A listing is stronger
            # evidence than any number of failed probes: the posting is on a board right now.
            # This is half the drain the probe owes itself (the other half is an `alive` probe),
            # and it is what stops a strike earned during a CDN outage surviving to meet a
            # second one weeks later and close a posting nobody ever measured as dead twice in
            # a row.
            values["death_strikes"] = 0
            if row.status == "closed":
                values["status"] = "open"
                values["closed_at"] = None
                if run_id is not None:
                    append_event(conn, row.id, "reopened", run_id)
                result.reopened += 1
        # The whole REVISION is skipped for a secondhand body, not merely the two columns.
        # Eligibility reads the CURRENT `posting_versions` row, so leaving `_insert_version` armed
        # while withholding `postings.content_hash` would put an aggregator's text at the head of
        # the version chain — the exact substitution — AND leave the posting's own hash naming a
        # version that is no longer current. One condition, both halves (D-414(a)).
        if row.content_hash != new_hash and "body_text" not in raw.secondhand:
            values["content_hash"] = new_hash
            values["body_text"] = raw.body_text
            vid = _insert_version(conn, row.id, new_hash, raw.body_text, now, run_id, "revised")
            record_version_source(
                conn, posting_version_id=vid, run_id=run_id, source_url=source_url,
                source_record_id=raw.provider_posting_id, observed_at=now, payload_hash=new_hash,
            )
            # `posting_events.run_id` is NOT NULL, so a runless writer (`apply_refetched`)
            # appends no event — the `record_body_revision` rule. A scan always has a run.
            if run_id is not None:
                append_event(conn, row.id, "revised", run_id)
            result.revised += 1
        # A jobapps tier-1 record declares every column AND `"liveness"`, which leaves NOTHING
        # to write; `update_posting` then writes nothing (an empty UPDATE is a syntax error that
        # would abort the whole board's transaction). The identity write below still runs — it
        # recomputes from the ROW, which is the point of passing those values rather than reading
        # them off `raw`.
        update_posting(conn, row.id, values)
        # AFTER the update, so the identity is computed from what was just persisted. The
        # observation may have moved title or locations without producing a revision (the D25
        # rule above refreshes them regardless of content_hash), which moves an identity key.
        # Every identity-bearing value is read the same way `content_hash` already was — out of
        # `values` when this observation wrote it, off the row when it did not. A secondhand
        # declaration (D-414(a)) leaves title and locations on the row, so reading them from `raw`
        # would key the posting on a value NO row holds, and dedup would suppress against evidence
        # that exists nowhere.
        #
        # The body reaches the identity only through `body_evidence`, i.e. `normalize_body`, and
        # `content_hash` is the digest of that same normalisation. So when the stored hash equals
        # this observation's, the observed body yields the stored body's identities and the
        # stored body is not read (T362 follow-up: 636,778 one-row reads on a nightly clone). The
        # stored hash names the stored body on every row (checked on all 1,425,019, 2026-11-27).
        # Only a secondhand body that differs still needs the stored one.
        _write_posting_identity(
            conn, raw, posting_id=int(row.id), company_id=company_id,
            company_name=company_name,
            title=values.get("title", row.title),
            locations=values.get("locations_json", row.locations_json),
            content_hash=values.get("content_hash", row.content_hash),
            body_text=(
                values["body_text"]
                if "body_text" in values
                else raw.body_text
                if row.content_hash == new_hash
                else conn.execute(
                    select(posting_blobs.c.body).where(posting_blobs.c.posting_id == row.id)
                ).scalar_one()
            ),
            first_seen_at=row.first_seen_at, now=now,
        )
    return result


def _write_posting_identity(
    conn: Connection,
    raw: RawPosting,
    *,
    posting_id: int,
    company_id: int,
    company_name: str,
    title: str,
    locations: Any,
    content_hash: str,
    body_text: str,
    first_seen_at: datetime,
    now: datetime,
) -> None:
    """Keep this posting's stored identities current, inside the board's own transaction.

    P6 slice 2 §4, closing D-098: before this, `write_identities` had exactly one caller in
    `src/` — the manual `boardwatch identities backfill`. Nothing in the scan or pipeline path
    wrote identities, so **any** run that discovered one new posting left it uncovered,
    `identities_complete()` went False and duplicate suppression silently switched off
    corpus-wide.

    Written here rather than as a sweep in the pipeline, which is what D-098 had in mind when it
    priced this work at a second corpus-wide `body_text` load: every field `IdentityInputs`
    needs is already in hand at this point, so the cost is O(postings this board listed) and no
    body is loaded that was not already in memory.

    `title`, `locations`, `content_hash` and `body_text` are PASSED rather than read off `raw`,
    for the same reason `first_seen_at` already was: what the identity must name is what the ROW
    now holds, and after a secondhand declaration (D-414(a)) each can come off the row instead of
    off this observation. `body_text` matters here as much as `content_hash` and used to be read
    from `raw`: `compute_identities` reads it, and on a secondhand UPDATE whose stored provider
    body is empty while Indeed's is not, the aggregator's text would let it record an `exact_quad`
    the persisted row cannot reproduce — `identities verify` would then read stale and the leakage
    metrics would carry a claim no recomputation from the row could confirm. `url` is deliberately
    NOT among the passed values, and that is measured rather than assumed: `compute_identities`
    reads company / provider_posting_id / title / locations / content_hash / body_text /
    company_name and never touches `IdentityInputs.url`, so passing the row's URL instead of the
    observation's produces byte-identical stored identities. URL only ranks survivors in
    `core.dedup`, off a separate loader that reads the COLUMN back. A parameter that cannot change
    an output is not a safeguard, it is a claim nobody can test.

    Deliberately NOT wrapped in a try/except. A failure fails the board's transaction, so the
    posting and its identity commit or vanish together — the D16 property this module is built
    on. A posting stored without its identity is exactly the state that disables suppression.
    """
    write_identities(
        conn,
        posting_id,
        compute_identities(
            IdentityInputs(
                posting_id=posting_id,
                company_id=company_id,
                company_name=company_name,
                provider_posting_id=raw.provider_posting_id,
                title=title,
                # Mirrors identity_queries.load_identity_inputs' coercion: non-string elements
                # are dropped, not stringified, so a JSON `[null]` cannot become the truthy
                # location component `["none"]` and let two postings suppress on evidence
                # neither one has. The guard also earns its keep on the `locations_json` column,
                # which is JSON and hands back whatever was stored.
                locations=(
                    [x for x in locations if isinstance(x, str)]
                    if isinstance(locations, list)
                    else None
                ),
                content_hash=content_hash,
                body_text=body_text,
                url=raw.url,
                first_seen_at=first_seen_at,
            )
        ),
        now=now,
    )


def _insert_version(
    conn: Connection, posting_id: int, content_hash: str, body_text: str,
    captured_at: datetime, run_id: int | None, capture_reason: str,
) -> int:
    """Append an immutable content version (D29). Called on new and body-revision only."""
    return int(
        conn.execute(
            insert(posting_versions).values(
                posting_id=posting_id, content_hash=content_hash, body_text=body_text,
                captured_at=captured_at, run_id=run_id, capture_reason=capture_reason,
            )
        ).inserted_primary_key[0]  # type: ignore[index]
    )


# Which columns each declarable field owns. The `title` -> normalized_title and `salary` -> four
# columns fan-outs live HERE and not in the declaration, so a lane declares what it observed and
# can never leave a derived column refreshed from a value the row no longer holds.
_SECONDHAND_COLUMNS: dict[SecondhandField, tuple[str, ...]] = {
    "title": ("title", "normalized_title"),
    "url": ("url",),
    "locations": ("locations_json",),
    "remote_policy": ("remote_policy",),
    "department": ("department",),
    "posted_at": ("posted_at",),
    "updated_at": ("updated_at",),
    # DELIBERATELY EMPTY, and the only entry that is. `content_hash` and `body_text` are not
    # `_mutable_fields` columns: `_apply_listed` writes them inside the revision branch, together
    # with the immutable `posting_versions` row and the `revised` event, and all four have to be
    # withheld or none of them. So the declaration is honoured at that branch's own condition and
    # there is nothing left for this map to drop. The emptiness is asserted rather than assumed by
    # test_body_text_is_declarable_but_owns_no_mutable_column, and the exhaustiveness assertion in
    # test_every_column_the_writer_refreshes_is_classified_exactly_once still forces any FUTURE
    # declarable field into this map.
    "body_text": (),
    "salary": ("salary_min", "salary_max", "salary_currency", "salary_period"),
    "raw_json": ("raw_json",),
    # `last_seen_at` is the ONE column `_mutable_fields` writes that is the observation's own
    # claim rather than the provider's, so it is the one column no FIDELITY declaration may
    # withhold -- and it is exactly what `"liveness"` is a declaration about. An observation that
    # did not look cannot move it. The three other things a sighting does -- `consecutive_missing`,
    # `death_strikes` and the reopen -- are not `_mutable_fields` columns either; like
    # `content_hash`/`body_text` they are written at their own branch in `_apply_listed`, which
    # reads the declaration there.
    "liveness": ("last_seen_at",),
}


def _refreshed_fields(raw: RawPosting, now: datetime) -> dict[str, Any]:
    """`_mutable_fields` minus the columns this observation is not the record of truth for.

    D-414(a). D25 refreshes every provider-sourced field regardless of `content_hash`, which is
    right for a provider reading the employer's own board and wrong for an aggregator lane whose
    hit converged onto that provider's `(company_id, provider_posting_id)`: the lane never looked
    at the provider's `remote_policy`, `department` or `salary_*` at all, and the location it did
    read is its own index of the posting, not the employer's field. Writing either over a
    provider's row is a live deletion path — with `location_filter_mode = "hard"` a posting the
    provider recorded as remote and the aggregator renders as one metro is hard-vetoed, and a lead
    the pipeline already held is dropped in the same run, because the lane stage runs after the
    scan and before the ranker.

    UPDATE PATH ONLY. `_inserted_fields` is the INSERT half and they differ on purpose, because
    the two paths lose different things: on UPDATE a prior observation exists and withholding
    preserves it, while on INSERT withholding replaces a value the lane genuinely holds with a
    schema default. The one INSERT exception is stated there.

    No FIDELITY declaration may withhold `last_seen_at` or the miss counters: a listing by
    something that looked is positive evidence the posting is ALIVE regardless of whose text
    arrived, so `consecutive_missing` and `death_strikes` still reset — otherwise a stale strike
    survives to meet a second one and closes a posting the lane just watched being served. The
    separate `"liveness"` member is the case where nothing looked: `lanes/jobapps.py` walks a
    static local directory and re-lists every record in it on every run, so its listing erased
    the board scan's own miss an hour after the scan measured it. That member takes
    `last_seen_at` off the UPDATE here, and `_apply_listed` withholds the two counters and the
    reopen at the branch that writes them.

    The `content_hash` / `body_text` pair is NOT here because it is not a `_mutable_fields` column;
    it is written in `_apply_listed`'s revision branch, which reads the declaration itself.

    `del` rather than `pop(name, None)`: a rename that leaves `_SECONDHAND_COLUMNS` pointing at a
    column `_mutable_fields` no longer writes must fail loudly, not silently stop protecting it.
    """
    fields = _mutable_fields(raw, now)
    for name in raw.secondhand:
        for column in _SECONDHAND_COLUMNS[name]:
            del fields[column]
    return fields


def _inserted_fields(raw: RawPosting, now: datetime) -> dict[str, Any]:
    """`_mutable_fields` with a secondhand LOCATION downgraded to no location evidence at all.

    D-414(a), and the reason the INSERT needs a rule of its own after all. The original split said
    a secondhand INSERT is harmless because a later provider board scan corrects it. That is FALSE
    for a lane-first company, and the store says why three times: `upsert_lane_company` writes
    `watched=False` (D-285: a watched row on a provider the scanner cannot parse would add an
    `unknown provider` line to every run forever); `get_watched_companies` filters
    `watched.is_(True)`; and `scan.coordinator` takes its company rows from nowhere else. A TIER-2
    hit stays `watched=False` (its `indeed` provider is not scannable), so its INSERT is the only
    writer that row will ever have. A TIER-1 hit is now auto-watched (`watch=True`), so a scan DOES
    correct it — next non-`unchanged` run, not this one, because the lane stage runs
    after the scan. Either way this INSERT's location decides at
    least one run, and a location the aggregator assigned that classifies `non_us` would hard-veto —
    DELETE — the lead under `location_filter_mode = "hard"` on a role never placed outside the US.
    `classify_location` is a positive US allowlist that drops only a CONFIRMED non-US posting, so a
    US metro or an unresolved string is KEPT: the hazard is a false `non_us`, not a metro.

    FAIL-SAFE DIRECTION, chosen for THIS gate and different from the one next door. The location
    gate's failure modes are not symmetric: a false `non_us` DELETES a real lead permanently and
    invisibly, while a false `unknown` merely declines to filter one. `classify_location` builds a
    per-segment verdict list and returns `unknown` when it is empty, so `[]` classifies `unknown` —
    which the hard gate KEEPS (owner's fail-open ruling, D-251). Recording no location is therefore
    the direction that cannot delete. It costs the location-bearing identity kinds: with `[]`,
    `normalized_locations` returns None and `compute_identities` emits no `company_title_location`,
    `cross_host` or `exact_quad`, so this row can neither suppress nor be suppressed on a place the
    aggregator assigned. That is the same direction — no evidence is not evidence of sameness.

    ONLY `locations`, and the rest of the declaration is deliberately still written. `title` and
    `url` cannot be withheld and leave a usable row, and `title` is the field the lane's own search
    facet matched on, which is the closest to first-hand anything it carries. `department`,
    `salary_*`, `posted_at`, `updated_at` and `raw_json` move a score or a display line; none of
    them can veto. `remote_policy` arrives `unknown` from the lane anyway. Location is singled out
    because it is the one declared field that BOTH hard-vetoes and can be withheld without making
    the row unusable. The residual exposure is recorded rather than widened: an exclude-title
    filter reads Indeed's title, so a lane-first row whose title the aggregator re-worded can still
    be filtered on a string the employer never wrote.
    """
    fields = _mutable_fields(raw, now)
    if "locations" in raw.secondhand:
        fields["locations_json"] = []
    return fields


def _mutable_fields(raw: RawPosting, now: datetime) -> dict[str, Any]:
    """All provider-sourced mutable fields + raw_json (the D25 persistence rule)."""
    return {
        "title": raw.title,
        "normalized_title": normalize_title(raw.title),
        "url": raw.url,
        "locations_json": raw.locations,
        "remote_policy": raw.remote_policy,
        "department": raw.department,
        "posted_at": raw.posted_at,
        "updated_at": raw.updated_at,
        "salary_min": raw.salary_min,
        "salary_max": raw.salary_max,
        "salary_currency": raw.salary_currency,
        "salary_period": raw.salary_period,
        "raw_json": raw.raw_json,
        "last_seen_at": now,
    }


def _reset_listed_but_unrefreshed(
    conn: Connection,
    raw_postings: list[RawPosting],
    listed_ids: frozenset[str],
    company_id: int,
) -> None:
    """D23 for subset-detail providers, on BOTH complete and partial snapshots: a posting
    positively LISTED but not among the refreshed postings (SmartRecruiters known/skipped)
    is untouched by _apply_listed, so reset its miss counter and death strikes here: the board
    showing it answers the probe that said it was gone (T419). No-op when listed_ids is empty —
    single-request providers already reset every listed posting via _apply_listed."""
    if not listed_ids:
        return
    applied = {raw.provider_posting_id for raw in raw_postings}
    to_reset = tuple(listed_ids - applied)
    if not to_reset:
        return
    # `open_as_filter()` for the reason `_process_missing` gives: from three ids the bare status
    # term walks every open posting in the store, ~41 s a Workday board on run 489.
    conn.execute(
        update(postings)
        .where(
            postings.c.company_id == company_id,
            open_as_filter(),
            postings.c.provider_posting_id.in_(to_reset),
            or_(postings.c.consecutive_missing != 0, postings.c.death_strikes != 0),
        )
        .values(consecutive_missing=0, death_strikes=0)
    )


def _empty_complete_is_evidence_of_nothing(
    conn: Connection, snapshot: BoardSnapshot, company_id: int
) -> bool:
    """Is this a `complete` snapshot listing NOTHING for a board that still holds open postings?

    `listed_ids` is consulted as well as `postings`: a multi-request provider fetches details
    only for unseen postings, so an empty `postings` list with a non-empty `listed_ids` is a
    board where every posting was already known — a normal, fully-listed board, not an empty one.
    """
    if snapshot.postings or snapshot.listed_ids:
        return False
    open_now = conn.execute(
        select(func.count())
        .select_from(postings)
        .where(postings.c.company_id == company_id, func.likely(postings.c.status == "open"))
    ).scalar_one()
    return int(open_now) > 0


def _process_missing(
    conn: Connection,
    raw_postings: list[RawPosting],
    listed_ids: frozenset[str],
    company_id: int,
    run_id: int,
) -> int:
    """Close postings absent from the board (complete snapshots only). `listed_ids` is the
    full live inventory when the provider fetched only a subset of details (SmartRecruiters
    skips known postings); it falls back to the applied postings for single-request providers
    that return the whole board. Listed-but-skipped rows already had their miss counter reset
    by _reset_listed_but_unrefreshed, so this loop only skips or closes."""
    applied = {raw.provider_posting_id for raw in raw_postings}
    effective = listed_ids or frozenset(applied)
    # `open_as_filter()` is a no-op on the value that keeps `status` out of index selection.
    # Without it SQLite (no ANALYZE stats) answers `company_id = ? AND status = ?` from
    # `ix_postings_status_posted_at`, walking every OPEN posting in the store to find one board's,
    # once per applied board. With the pages cached that is ~1 s; on a 16 GB store under memory
    # pressure it was ~40 s a board and serialised the scan (run 478: 141 boards in 88 min). The
    # company index answers it from the board's own rows.
    open_rows = conn.execute(
        select(
            postings.c.id, postings.c.provider_posting_id, postings.c.consecutive_missing
        ).where(postings.c.company_id == company_id, open_as_filter())
    ).all()
    closed = 0
    now = utcnow()
    for row in open_rows:
        if row.provider_posting_id in effective:
            continue
        misses = row.consecutive_missing + 1
        if misses >= CLOSE_AFTER_MISSES:
            conn.execute(
                update(postings)
                .where(postings.c.id == row.id)
                .values(consecutive_missing=misses, status="closed", closed_at=now)
            )
            append_event(conn, row.id, "closed", run_id)
            closed += 1
        else:
            conn.execute(
                update(postings)
                .where(postings.c.id == row.id)
                .values(consecutive_missing=misses)
            )
    return closed


def _advance_window(
    conn: Connection,
    snapshot: BoardSnapshot,
    company_id: int,
    gate_key: str,
    at: datetime,
    result: ApplyResult,
) -> None:
    """Move the board's window watermark to `at` when this listing DRAINED (T348): a window or a
    head scan read to its end with every detail fetched (`head`), or a full listing that was
    `complete` and not refused by the empty guard. A `partial`, `failed` or guarded listing leaves
    the row alone, so whatever it deferred or missed is asked for again from the old watermark.

    The row is bound to the board URL and the listing gate key it was read under. A full listing
    rewrites the binding; a window drained under another binding moves nothing. Each instant only
    moves forward.
    """
    full = snapshot.released_after is None and not snapshot.head_scan
    drained = (
        snapshot.status == "complete" and full and not result.empty_complete_guarded
    ) or (snapshot.status == "head" and not full)
    if not drained:
        return
    held = conn.execute(
        select(board_windows).where(board_windows.c.company_id == company_id)
    ).first()
    bound = held is not None and (held.board_url, held.gate_key) == (snapshot.url, gate_key)
    if held is None or not bound:
        if not full:
            return
        released, swept = at, at
    else:
        released = max(held.released_through, at)
        swept = max(held.swept_through, at) if full else held.swept_through
    stmt = sqlite_insert(board_windows).values(
        company_id=company_id, board_url=snapshot.url, gate_key=gate_key,
        released_through=released, swept_through=swept,
    )
    conn.execute(stmt.on_conflict_do_update(
        index_elements=[board_windows.c.company_id],
        set_={
            "board_url": stmt.excluded.board_url,
            "gate_key": stmt.excluded.gate_key,
            "released_through": stmt.excluded.released_through,
            "swept_through": stmt.excluded.swept_through,
        },
    ))


def _persist_validators(
    conn: Connection, snapshot: BoardSnapshot, gate_key: str | None = None
) -> None:
    """D22: complete snapshots only; same transaction as the applied inventory. `gate_key` is the
    listing gate the scan ran under (T355), stored so a gating provider reuses the validator only
    under that gate."""
    observed = snapshot.observed_validators
    if observed is None:
        return
    stmt = sqlite_insert(http_cache).values(
        url=snapshot.url,
        etag=observed.etag,
        last_modified=observed.last_modified,
        fetched_at=utcnow(),
        status=200,
        gate_key=gate_key,
    )
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[http_cache.c.url],
            set_={
                "etag": stmt.excluded.etag,
                "last_modified": stmt.excluded.last_modified,
                "fetched_at": stmt.excluded.fetched_at,
                "status": stmt.excluded.status,
                "gate_key": stmt.excluded.gate_key,
            },
        )
    )


def _scan_row(
    conn: Connection,
    run_id: int,
    company_id: int,
    started_at: datetime,
    status: str,
    listed: int,
    error: str | None,
    *,
    snapshot: BoardSnapshot | None = None,
    costs: BoardSnapshot | None = None,
    scan_kind: str = "board",
    lane: str | None = None,
    pipeline_scan: bool = False,
    empty_guarded: bool = False,
) -> None:
    costs = snapshot if costs is None else costs
    conn.execute(
        insert(board_scans).values(
            run_id=run_id,
            company_id=company_id,
            started_at=started_at,
            finished_at=utcnow(),
            status=status,
            postings_listed=listed,
            error=error,
            dead=snapshot is not None and snapshot.status == "failed" and snapshot.dead,
            pipeline_scan=pipeline_scan,
            empty_guarded=empty_guarded,
            scan_kind=scan_kind,
            lane=lane,
            # NULL, not 0, when there is no snapshot: a failed board's coverage is undefined.
            board_reported_total=None if snapshot is None else snapshot.board_reported_total,
            board_enumerated=None if snapshot is None else snapshot.board_enumerated,
            detail_deferred=None if snapshot is None else snapshot.detail_deferred,
            listing_gated=(
                None
                if snapshot is None or snapshot.status == "failed"
                else len(snapshot.gated_listings)
            ),
            board_total_censored=(
                None
                if snapshot is None or snapshot.board_total_censored is None
                else int(snapshot.board_total_censored)
            ),
            listing_pages=None if snapshot is None else snapshot.listing_pages,
            head_pages=None if snapshot is None else snapshot.head_pages,
            head_missed=None if snapshot is None else snapshot.head_missed,
            listing_runs=None if snapshot is None else snapshot.listing_runs,
            # What the board's requests cost (T343), from `costs`: an unchanged board (a 304)
            # still made its request, though its snapshot's other counts are not written.
            fetch_requests=None if costs is None else costs.fetch_requests,
            request_seconds=None if costs is None else costs.request_seconds,
            detail_fetches=None if costs is None else costs.detail_fetches,
            released_after=None if snapshot is None else snapshot.released_after,
            head_scan=snapshot is not None and snapshot.head_scan,
        )
    )
