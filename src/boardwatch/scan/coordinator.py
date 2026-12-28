"""Scan coordinator — D16's other half.

Builds each BoardRequest from provider.board_url(slug) + the http_cache row
for that exact URL (D22), dispatches fetches to the worker pool, applies each
returned snapshot serially via apply_board (the single writer), and finalizes
the runs row. insert_run happens at scan start so started_at is queryable
while the scan runs (§0.3).
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from filelock import FileLock, Timeout
from rich.console import Console
from sqlalchemy import Connection, Engine, func, select

from boardwatch.core.clock import utcnow
from boardwatch.core.lock_reclaim import RECLAIM_POLL_SECONDS, RECLAIM_WINDOW_SECONDS
from boardwatch.core.models import BoardRequest, BoardSnapshot, ListingGate
from boardwatch.core.politeness import Fetcher, HostCost, host_key
from boardwatch.core.settings import Settings
from boardwatch.notify.scan_health import degraded_scan_alert
from boardwatch.pipeline.progress import StageProgress
from boardwatch.providers.base import Provider
from boardwatch.providers.registry import build_providers
from boardwatch.rank.heuristic import ProfileView, profile_view_from_row
from boardwatch.rank.leveling import LevelingError
from boardwatch.rank.listing_gate import (
    LISTING_GATE_OFF_KEY,
    build_listing_gate,
    listing_gate_key,
)
from boardwatch.rank.role_taxonomy import RoleTaxonomy, RoleTaxonomyError, load_role_taxonomy
from boardwatch.rank.title_band import load_entry_tier
from boardwatch.scan.apply import apply_board
from boardwatch.scan.board_moves import (
    DeadBoard,
    SilentBoard,
    dead_boards_alert,
    dead_for_three_scans,
    silent_boards,
    silent_boards_alert,
)
from boardwatch.scan.resume import (
    ResumePoint,
    require_current_schema,
    resolve_resume,
    scan_manifest,
    settled_event_counts,
)
from boardwatch.scan.sweep import (
    WINDOW_PROVIDERS,
    BoardWindow,
    armed_providers,
    head_scan,
    night_of,
    released_after,
    sweep_slots,
)
from boardwatch.scan.workers import board_deadline_snapshot, fetch_board_job
from boardwatch.store.app_state import HostBusy, get_host_busy, set_host_busy
from boardwatch.store.db import ensure_schema
from boardwatch.store.pending_details import count_pending_records, load_pending_details
from boardwatch.store.queries import (
    RUN_FAILED,
    RUN_OK,
    finalize_run,
    finish_run,
    get_profile,
    get_validators,
    get_watched_companies,
    insert_run,
    open_as_filter,
    reopen_run,
    write_scan_manifest,
)
from boardwatch.store.sweep_queries import FULL_LISTING, latest_complete_listings
from boardwatch.store.tables import board_scans, board_windows, companies, postings, runs

SCAN_LOCK_MESSAGE = "another scan is already running; try again when it finishes."


#: T560. How long second tries may go on once no first try is left anywhere; none starts later.
RETRY_TAIL_SECONDS = 180.0


class ScanLockHeldError(Exception):
    """Raised when another scan process holds the scan lock (D20). Added in Task 9."""


def _lock_meta_path(lock_path: Path) -> Path:
    return lock_path.with_name(lock_path.name + ".meta")


def _write_lock_meta(meta_path: Path) -> None:
    """Best-effort, message-only sidecar (P3 slice 2 item 1). `filelock` is the sole lock
    authority — this file is never read to decide whether to acquire or release; it only lets a
    held lock name the blocking process. Written atomically (temp file + `os.replace`) so a
    reader never observes a partial write. A write failure must not abort the scan over a
    cosmetic feature, so it degrades to no sidecar (contention falls back to the generic
    message) rather than raising.
    """
    payload = {
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "started_at": utcnow().isoformat(),
    }
    tmp_path = meta_path.with_name(meta_path.name + ".tmp")
    try:
        tmp_path.write_text(json.dumps(payload))
        os.replace(tmp_path, meta_path)
    except OSError:
        pass


def _remove_lock_meta(meta_path: Path) -> None:
    """Best-effort removal; must never mask the run's actual outcome."""
    try:
        meta_path.unlink()
    except OSError:
        pass


def _lock_held_message(lock_path: Path, meta_path: Path) -> str:
    """Loud message naming the blocking pid/host/started_at when the sidecar is present and
    valid; the generic `SCAN_LOCK_MESSAGE` otherwise (missing, unreadable, or malformed sidecar —
    a stale/corrupt sidecar is cosmetic here, never a correctness issue, per D-043)."""
    try:
        payload = json.loads(meta_path.read_text())
        pid = payload["pid"]
        hostname = payload["hostname"]
        started_at = payload["started_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return SCAN_LOCK_MESSAGE
    return (
        f"another scan is already running — held by pid {pid} on {hostname} since "
        f"{started_at}. If that process is gone, the lock is stale; remove {lock_path} "
        "to clear it."
    )


def is_systemic_scan_outage(
    *, attempted: int, complete: int, unchanged: int, partial: int, head: int = 0
) -> bool:
    """CLAUDE.md's fail-safe table: "systemic outage => fatal (prevents the silent empty day)".

    Boards were attempted and NOT ONE returned any usable postings — none complete, none
    unchanged, none even `partial` — is a DNS/network-wide failure, not a few dead slugs. A
    `partial` board holds REAL POSTINGS, so a scan containing one has evidence in hand and is
    degraded success, never the silent empty day this guard exists to prevent; it is reported
    by `notify/scan_health.degraded_scan_alert` instead. This is the single predicate both
    `run_scan` (standalone) and `run_pipeline` classify a run's outcome by, so the two callers
    can never disagree on the same event (D-037). A `head` board (T340) read the listing it
    set out to read, so a night of head scans is not an outage either.
    """
    return attempted > 0 and complete == 0 and unchanged == 0 and partial == 0 and head == 0


def systemic_scan_outage_reason(attempted: int) -> str:
    """The operator's sentence for the outage the predicate above detects.

    Shared for exactly the reason the predicate is (D-037): `run_scan` and `run_pipeline` both
    persist this sentence onto the run row, and two hand-written copies would drift into two
    different accounts of one event. A `failed` row is only useful if it says why, and this is
    the whole of the why for the outage case — though every board in it failed outright, so
    each also contributes an error line of its own.
    """
    return (
        f"systemic scan outage: {attempted} boards attempted, "
        "none returned any usable postings"
    )


@dataclass
class ProviderFetchCost:
    """What one provider's boards cost this run, in FETCH wall clock.

    `untimed` is its own field rather than an absence: a snapshot reaching the coordinator
    with `fetch_seconds is None` did not go through the timing seam (the belt-and-braces
    worker-error fallback builds one directly), and folding those into `seconds` as 0.0 would
    quietly understate the total. A reader can then see that the number is partial.
    """

    boards: int = 0
    seconds: float = 0.0
    untimed: int = 0


@dataclass
class ScanSummary:
    companies: int = 0
    providers: int = 0
    complete: int = 0
    partial: int = 0
    failed: int = 0
    unchanged: int = 0
    head: int = 0  # T340: newest-first boards read only to their head; they close nothing
    new: int = 0
    closed: int = 0
    reopened: int = 0
    postings_seen: int = 0
    open_postings: int = 0
    #: Boards whose `complete` snapshot listed ZERO postings while the board still held open
    #: ones, so its closures were refused (`scan/apply._empty_complete_is_evidence_of_nothing`).
    #: Slugs, not a count, because "which board" is the operator's first question and a bare
    #: number cannot answer it.
    empty_complete_guarded: list[str] = field(default_factory=list)
    #: T74. Requests retried across the run because a provider answered a status IT has measured
    #: to be a transient throttle rather than a refusal (eightfold's HTTP 405). A COUNT, because
    #: the question it answers is "what did the throttle cost this run in extra requests".
    throttle_retries: int = 0
    #: Slugs of boards that ABANDONED at least one request to that throttle after exhausting its
    #: retries — so each of those boards is missing rows and is `partial` by construction. Slugs
    #: rather than a count, for the reason `empty_complete_guarded` gives: "which board" is the
    #: operator's first question, and a bare number cannot answer it. A silent retry that hid a
    #: provider going PERMANENTLY 405 would be a monitoring failure; this is what makes it loud.
    throttle_exhausted: list[str] = field(default_factory=list)
    #: T560. Boards with a refused request that were asked a second time, those of them whose
    #: second answer was better, and those `RETRY_TAIL_SECONDS` left unasked (their first
    #: answer was applied).
    retried: int = 0
    retried_better: int = 0
    retry_not_asked: int = 0
    #: T354e. The pending-detail dispositions this run RECONCILED (`scan.apply` wrote them
    #: inside each board's transaction), tallied at the coordinator from `pending_outcomes`
    #: only after that board's apply COMMITTED (fix round 1): a rolled-back board's
    #: records survive, so its heals and drops never reconciled and are not counted.
    #: One counter per disposition, so `failed`/`deferred` (records kept or opened
    #: tonight) are never folded into their neighbours; a stripped heal is a
    #: `deferred` on the cap's verdict and counts there, never as a heal.
    #: `pending_retry_gets` is different: the requests actually SENT trying them
    #: (transport retries included), counted before the apply, because a rollback
    #: does not unsend them. `pending_open` is the store's own count one read after
    #: the scan — a different path from the tally, so the two figures can disagree
    #: visibly instead of agreeing by construction.
    pending_healed: int = 0
    pending_failed: int = 0
    pending_deferred: int = 0
    pending_gone: int = 0
    pending_expired: int = 0
    pending_dropped: int = 0
    pending_retry_gets: int = 0
    pending_open: int | None = None
    # FETCH wall clock per provider (D-330). Keyed by `BoardRequest.provider`, so a provider
    # that contributed no work is absent rather than present at zero.
    fetch_cost: dict[str, ProviderFetchCost] = field(default_factory=dict)
    #: T343. What each host cost this scan's `Fetcher`, keyed by `host_key`.
    host_cost: dict[str, HostCost] = field(default_factory=dict)
    #: T360. `time.monotonic()` when dispatch began, the clock `HostCost.first_at` is read on, so
    #: a host's first request can be told as seconds into the scan. None until dispatch.
    dispatch_started: float | None = None
    #: Listings ruled out by the listing gate, by veto. Empty when the gate is not armed.
    listing_gated: Counter[str] = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    dead_boards: list[DeadBoard] = field(default_factory=list)
    #: T502: failing for days, whatever the reason, so a long-dead board is in both lists.
    silent_boards: list[SilentBoard] = field(default_factory=list)
    # Set once the runs row exists. The pipeline reads it rather than minting its own, so the
    # INSERT stays inside the scan lock (see pipeline/runner.py).
    run_id: int = 0

    @property
    def newly_dead(self) -> list[DeadBoard]:
        """`dead_boards` without the silent ones: a report names each board once."""
        silent = {board.company_id for board in self.silent_boards}
        return [board for board in self.dead_boards if board.company_id not in silent]


_GateInputs = tuple[ProfileView, RoleTaxonomy | None, str]


def _listing_gate_inputs(
    conn: Connection, settings: Settings, *, fresh_audit: bool = True
) -> _GateInputs | None:
    """What this scan's gate is built from, today's profile and taxonomy, or None for no gate.

    Built per scan, so a changed profile or taxonomy applies to every listing the next scan reads.
    `fresh_audit` truncates the audit file. A continued scan (T353) appends to its run's trace
    instead, so the killed attempt's gated listings stay readable.
    """
    if not settings.listing_gate:
        return None
    row = get_profile(conn)
    if row is None:
        return None
    try:
        taxonomy = load_role_taxonomy(settings.config_dir)
        profile = profile_view_from_row(row, load_entry_tier(settings.config_dir, row))
        if fresh_audit:
            _gated_audit_path(settings).write_text("")
    except (RoleTaxonomyError, LevelingError, OSError, UnicodeError):
        return None  # the ranker reports a broken file; fetching everything loses nothing
    return profile, taxonomy, settings.location_filter_mode


def _armed_listing_gate(conn: Connection, settings: Settings) -> ListingGate | None:
    """The gate for this scan, and a fresh audit file."""
    inputs = _listing_gate_inputs(conn, settings)
    return None if inputs is None else build_listing_gate(*inputs)


def _gated_audit_path(settings: Settings) -> Path:
    return settings.data_dir / "listing_gated.jsonl"


def _record_gated(
    settings: Settings, summary: ScanSummary, slug: str, provider: str, snapshot: BoardSnapshot
) -> None:
    """Keep what the gate ruled out readable: those postings have no row, so this is the trace."""
    if not snapshot.gated_listings:
        return
    summary.listing_gated.update(listing.reason for listing in snapshot.gated_listings)
    try:
        with _gated_audit_path(settings).open("a") as audit:
            for listing in snapshot.gated_listings:
                row = {"provider": provider, "slug": slug, **listing._asdict()}
                audit.write(json.dumps(row) + "\n")
    except OSError as exc:  # the trace is lost, not the scan
        summary.errors.append(f"listing gate audit: {exc}")


def _returned(future: Future[BoardSnapshot]) -> BoardSnapshot | None:
    """What a cap-failed board's thread returned, or None while it runs or if it raised (T248)."""
    if not future.done() or future.exception() is not None:
        return None
    return future.result()


def host_queues(
    work: list[tuple[Any, Provider, BoardRequest]],
    busy_seconds: Mapping[str, float] | None = None,
    request_floor_seconds: float = 1.0,
) -> list[list[tuple[Any, Provider, BoardRequest]]]:
    """Split the boards into ONE QUEUE PER HOST, the longest expected chain first.

    `Fetcher` serializes same-host requests for their full duration, so two boards on one host
    can never overlap however many workers are running. Every worker that picks up the second
    one blocks doing nothing — it is not slow work, it is no work. A host is therefore a serial
    channel, and the only schedulable unit is "this host's next board".

    The stored order is company rowid, which is the order boards were ADDED, and boards are
    added in per-provider batches. Five of the six providers serve every board from a single
    API host (`boards-api.greenhouse.io`, `api.ashbyhq.com`, `api.lever.co`,
    `apply.workable.com`, `api.smartrecruiters.com`); only Workday has one host per tenant.
    Measured on the run-128 fleet, the first SIXTEEN boards in rowid order are all on one host,
    so a `scan_workers = 4` pool starts with three workers idle and an eight-wide pool with
    seven.

    Grouping is by `politeness.host_key`, the same key the lock uses — never by provider name,
    which would put Workday's 135 distinct hosts in one bucket and serialize what already runs
    in parallel.

    The longest chain goes first, because a host's chain is serial and therefore the run's
    critical path: any slot it does not get is a slot the run ends late by. Its length is
    ESTIMATED in seconds as `max(busy_seconds[host], boards × request_floor_seconds)`:

    - `busy_seconds` is what the host cost the last complete pipeline scan (service plus pacing
      seconds, `HostCost`, kept by `store.app_state.set_host_busy`). Depth alone cannot see a
      one-board host whose chain is its detail fetches: `jobs.apple.com` is one board, 489
      requests and 1,705 s on run 2910, and sorted among ~1,100 single-board Workday hosts it
      started at 33 min and ended the scan at 61.6 min. The record is busy time and not span,
      because a span also counts the gaps a host sat idle waiting for a worker.
    - `boards × request_floor_seconds` is the least the chain can take: every board is at least
      one request and `Fetcher` paces each by the per-host delay. It is the estimate for a host
      with no record (a first scan, a new host) and a floor under a recorded one that has grown
      since. With no record at all every key is depth × a constant, so the order is the old
      deepest-queue-first order exactly: five boards on `api.lever.co` sort ahead of three on
      Greenhouse, as before. An unrecorded host therefore interleaves with recorded ones by its
      floor, never by a guess at its detail fetches.

    Equal estimates fall back to the old order: more boards first, then stored order, since
    `sorted` is stable. A fleet with no host collision at all is untouched.

    **The split cannot change what a completed run persists.** `detail_budget` is built for every
    board before this runs, and `known_posting_ids` is a board's own open set, which only its own
    apply changes (T350 loads it at dispatch); the queues partition the work, so the set of boards
    and their per-board closure sets are identical, whatever order the estimates give; an outcome
    that depends on timing, such as a board that runs into its deadline, can move, as under any
    order. Suppression
    is unaffected because `exact_quad` — the only suppressing kind — keys on `company_id`, and two
    boards are two `companies` rows, so no cross-host pair can ever collide. What DOES move is
    which boards a run killed midway got through: each apply commits on its own, so an interrupted
    run now leaves a different subset applied. Every one of them is still individually correct.
    """
    buckets: dict[str, list[tuple[Any, Provider, BoardRequest]]] = defaultdict(list)
    for item in work:
        buckets[host_key(item[2].url)].append(item)
    recorded = busy_seconds or {}

    def longest_first(host: str) -> tuple[float, int]:
        depth = len(buckets[host])
        return max(recorded.get(host, 0.0), depth * request_floor_seconds), depth

    return [buckets[host] for host in sorted(buckets, key=longest_first, reverse=True)]


def _read_host_busy(engine: Engine, console: Console | None) -> HostBusy | None:
    """The last host busy record, or None. It only orders the scan, so a store that cannot be
    read for it means today's depth order, never a scan that does not start (T360)."""
    try:
        with engine.connect() as conn:
            return get_host_busy(conn)
    except Exception as exc:
        if console is not None:
            console.print(f"scan: host busy-time record not read ({exc!r}); host order by depth",
                          markup=False)
        return None


def _write_host_busy(
    engine: Engine, run_id: int, costs: Mapping[str, HostCost], console: Console | None
) -> None:
    """Replace the host busy record with this scan's, or leave the prior one (T360).

    The record only orders the next scan, so a failure of the read, the write or its commit (a
    peer holding the writer lock past the busy timeout) is one log line and not a failed scan.
    A host with a request still in flight at the measurement (a board abandoned at its deadline)
    has an unfinished chain, so it keeps the larger of this measure and the prior record.
    """
    try:
        with engine.begin() as conn:
            prior = get_host_busy(conn)
            before = {} if prior is None else prior.seconds
            seconds = {
                host: max(cost.service_seconds + cost.pace_seconds, before.get(host, 0.0))
                if cost.in_flight else cost.service_seconds + cost.pace_seconds
                for host, cost in costs.items()
            }
            set_host_busy(conn, run_id, seconds)
    except Exception as exc:
        if console is not None:
            console.print(f"scan: host busy-time record not written ({exc!r}); prior record kept",
                          markup=False)


def _host_order_note(
    last_busy: HostBusy | None, queues: list[list[tuple[Any, Provider, BoardRequest]]]
) -> str:
    """The run-log line that says where this scan's host order came from (T360)."""
    hosts = [host_key(queue[0][2].url) for queue in queues]
    if last_busy is None:
        return f"scan: host order by boards per host (no busy-time record; {len(hosts)} hosts)"
    known = sum(host in last_busy.seconds for host in hosts)
    return (
        f"scan: host order by busy time of run {last_busy.run_id} "
        f"({known} of {len(hosts)} hosts recorded, {len(hosts) - known} new)"
    )


def take_ready(
    queues: list[list[tuple[Any, Provider, BoardRequest]]],
    busy: set[str],
    slots: int,
    in_flight: Counter[str] | None = None,
) -> list[tuple[Any, Provider, BoardRequest]]:
    """Pop the next board off up to `slots` hosts that are not already in flight.

    This is the whole of the host-aware ready queue (D-344 sized it and declined to build it;
    T38 built it). The pool's queue is FIFO and unbounded, so submitting every board up front
    made the SUBMISSION order the schedule: a round-robin gave each host one slot per round, and
    on the live 288-board fleet a round is 131 hosts wide, so the deepest host's second board sat
    behind 130 others and was not reached until ~72 minutes in. Its chain then ran alone past the
    end of every other provider — 27.6 minutes of run 3 with one worker busy and seven idle. No
    static order can fix that: pulling the chain forward instead parks workers on a host that is
    already busy, which the calibrated model prices at 105.5 min against today's 95.0.

    Submitting lazily makes the schedule a function of COMPLETIONS instead. A host's next board
    is offered the moment its previous one finishes, so every chain starts at round 0 and runs
    back to back, and `busy` guarantees a worker is never handed a board whose host is locked —
    the blocking this module's ordering has always been trying to avoid, now by construction
    rather than by heuristic. Same model, same fleet: 83.8 min.

    A provider that declares `max_boards_in_flight` (Eightfold, T323) is held to it across ALL its
    hosts, which `busy` cannot express: its tenants are different hosts on one backend whose
    throttle spans them. `in_flight` counts boards per provider name, and a queue head whose
    provider is at its cap is skipped exactly like a busy host: it keeps its place in the order,
    so it is offered ahead of everything behind it once one of that provider's boards is released.
    A provider without the attribute is never held to anything, and `in_flight=None` starts from
    none in flight.

    Mutates `queues` (pops the boards it hands out), `busy` (adds the hosts it commits) and
    `in_flight` (counts them), because the caller's next call must not re-offer any of them; the
    caller releases a host and its provider's count when its future is collected. Longest-chain-
    first is `host_queues`' order and is preserved by the scan, which is what keeps the critical
    path from being starved by 130 singletons.
    """
    if in_flight is None:
        in_flight = Counter()
    taken: list[tuple[Any, Provider, BoardRequest]] = []
    for queue in queues:
        if len(taken) >= slots:
            break
        if not queue:
            continue
        _, prov, request = queue[0]
        host = host_key(request.url)
        if host in busy:
            continue
        cap = getattr(prov, "max_boards_in_flight", None)
        if cap is not None and in_flight[request.provider] >= cap:
            continue
        busy.add(host)
        in_flight[request.provider] += 1
        taken.append(queue.pop(0))
    return taken


_Group = tuple[str, str]  # (provider name, the provider's own `throttle_group`)


class _Held(NamedTuple):
    """A refused board's first answer, not applied until it has been asked again (T560)."""

    row: Any
    prov: Provider
    request: BoardRequest
    snapshot: BoardSnapshot


def _throttle_group(prov: Provider, request: BoardRequest) -> _Group | None:
    declared = getattr(prov, "throttle_group", None)
    group = None if declared is None else declared(request.slug)
    return None if group is None else (request.provider, group)


def _worth(snapshot: BoardSnapshot) -> tuple[int, int, int]:
    """Which of a board's two answers to apply (T560): a read board over `partial` over
    `failed`, then the one that brought more ads with their text, then the one that listed more.
    The listing alone would let a second answer that listed every job and read none of them
    replace a first that had read forty. An answer the board deadline cut off is worth nothing."""
    kind = -1 if snapshot.capped else {"failed": 0, "partial": 1}.get(snapshot.status, 2)
    return kind, len(snapshot.postings), len(snapshot.listed_ids)


def default_providers() -> dict[str, Provider]:
    return build_providers()


@contextmanager
def scan_lease(settings: Settings) -> Iterator[None]:
    """Hold `scan.lock` for the body of the `with` — the ONE place it is acquired (T133).

    Two owners: standalone `run_scan`, and `run_pipeline`, which holds it for its whole run and
    calls `scan_under_lease` inside it. Never nested in one process: on POSIX `flock` is per open
    file description, so a second `FileLock` on this path contends with the first.
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = settings.data_dir / "scan.lock"
    meta_path = _lock_meta_path(lock_path)
    lock = FileLock(str(lock_path))
    # Before schema setup, the runs insert, any fetch (D20) — and re-asked until a deadline rather
    # than believed on the first refusal (D-227). A scan killed mid-run leaves Windows tearing its
    # handles down asynchronously, and during that window `filelock` reports `Timeout` for a lock
    # nobody holds; believing it would refuse the next scheduled scan and write nothing, which on
    # the unattended path is a silent empty day rather than a visible failure. The window is zero
    # off Windows, so POSIX asks exactly once and this stays the fail-fast path state test j
    # measures.
    deadline = time.monotonic() + RECLAIM_WINDOW_SECONDS
    while True:
        try:
            lock.acquire(blocking=False)
        except Timeout as exc:
            if time.monotonic() >= deadline:
                raise ScanLockHeldError(_lock_held_message(lock_path, meta_path)) from exc
            time.sleep(RECLAIM_POLL_SECONDS)
            continue
        break
    _write_lock_meta(meta_path)  # message-only; never governs the lock itself
    try:
        yield
    finally:
        _remove_lock_meta(meta_path)
        lock.release()


def run_scan(
    engine: Engine,
    settings: Settings,
    *,
    fetcher: Fetcher | None = None,
    providers: dict[str, Provider] | None = None,
    company: str | None = None,
    provider: str | Sequence[str] | None = None,
    employer: Callable[[str], bool] | None = None,
    finish: bool = True,
    on_run_started: Callable[[int], None] | None = None,
    console: Console | None = None,
    continue_scan: bool = False,
) -> ScanSummary:
    """`on_run_started`, if given, fires with the run id right after it is minted (SP2) --
    INSIDE this lock, before any board is fetched. It exists so a caller can start work that
    should overlap the scan (the pipeline's lane stage) as early as the id it needs is real,
    without that work ever taking this lock itself or seeing a row that does not exist yet.

    `company`, `provider` and `employer` (asked of each board's company name) narrow the scan. A
    narrowed scan is `incremental`: no nightly alarm or history reads it.
    """
    with scan_lease(settings):
        return scan_under_lease(
            engine,
            settings,
            fetcher=fetcher,
            providers=providers,
            company=company,
            provider=provider,
            employer=employer,
            finish=finish,
            on_run_started=on_run_started,
            console=console,
            continue_scan=continue_scan,
        )


def scan_under_lease(
    engine: Engine,
    settings: Settings,
    *,
    fetcher: Fetcher | None = None,
    providers: dict[str, Provider] | None = None,
    company: str | None = None,
    provider: str | Sequence[str] | None = None,
    employer: Callable[[str], bool] | None = None,
    finish: bool = True,
    on_run_started: Callable[[int], None] | None = None,
    console: Console | None = None,
    continue_scan: bool = False,
) -> ScanSummary:
    """`run_scan` without the acquisition, for a caller already inside `scan_lease`.

    `continue_scan` (T353) continues the newest unfinished pipeline scan under its own run id
    instead of minting one, or raises `ScanResumeRefusedError` having written nothing.
    """
    return _run_scan_locked(
        engine,
        settings,
        fetcher or Fetcher(settings),
        providers or default_providers(),
        company,
        provider,
        finish,
        on_run_started,
        console,
        continue_scan,
        employer,
    )


def _run_scan_locked(
    engine: Engine,
    settings: Settings,
    fetcher: Fetcher,
    providers: dict[str, Provider],
    company: str | None,
    provider: str | Sequence[str] | None,
    finish: bool = True,
    on_run_started: Callable[[int], None] | None = None,
    console: Console | None = None,
    continue_scan: bool = False,
    employer: Callable[[str], bool] | None = None,
) -> ScanSummary:
    scoped = company is not None or provider is not None or employer is not None
    if continue_scan:
        require_current_schema(engine)
    ensure_schema(engine)  # deferred to inside the lock: a REJECTED scan writes nothing
    summary = ScanSummary()

    with engine.connect() as conn:
        company_rows = get_watched_companies(conn, slug=company, provider=provider)
        if employer is not None:
            company_rows = [row for row in company_rows if employer(str(row.name))]
        gate_inputs = _listing_gate_inputs(conn, settings, fresh_audit=not continue_scan)
        manifest = scan_manifest(
            company_rows, company, provider,
            LISTING_GATE_OFF_KEY if gate_inputs is None else listing_gate_key(*gate_inputs),
            settings,
        )
        # Resolved before any write, so a refused resume (a changed manifest field, no run to
        # continue) leaves the store exactly as it found it.
        resume = resolve_resume(conn, manifest, utcnow()) if continue_scan else None
    if resume is not None:
        active_run_id = resume.run_id
        summary.errors = reopen_run(
            engine, active_run_id,
            f"scan: resumed at {utcnow().isoformat(timespec='seconds')} with "
            f"{len(resume.settled)} boards already settled",
        )
    else:
        # The insert stays INSIDE the lock, so a scan rejected for contention writes nothing at
        # all. `finish=False` means this scan is stage one of a pipeline: it records its counts
        # but the pipeline stamps finished_at, so a run is not "finished" the moment scan returns.
        active_run_id = insert_run(
            engine, incremental=scoped,
            kind="scan" if finish else "delivery",
        )
        write_scan_manifest(engine, active_run_id, manifest.as_json())
    summary.run_id = active_run_id
    if on_run_started is not None:
        on_run_started(active_run_id)
    try:
        return _scan_body(
            engine, settings, fetcher, providers, scoped,
            summary, company_rows, active_run_id, finish, console,
            gate_inputs=gate_inputs, gate_key=manifest.listing_gate_key, resume=resume,
        )
    except BaseException as exc:
        # The row exists from here on, and on an exception the caller never learns its id —
        # `run_scan` returns nothing to read `ScanSummary.run_id` from. So the scan closes it
        # itself, unconditionally, even when `finish=False`. Without this, Ctrl-C during the
        # multi-board fetch loop leaves a row that `doctor` reports as in progress forever,
        # one more per retry. This is the scan-side half of the same guard the pipeline holds.
        # `failed`, not the default `ok`: this row is closed with a finished_at, so nothing
        # downstream can tell it apart from a clean run by timestamps alone — `doctor` looks
        # only for a NULL finished_at. Under `boardwatch run` the scan is called outside the
        # pipeline's own try, so this handler is the ONLY place a scan abort is ever recorded.
        finish_run(
            engine, active_run_id, errors=[f"scan: aborted: {exc!r}"], status=RUN_FAILED
        )
        raise


def _reads_known_ids(provider: Provider | None) -> bool:
    """Whether the provider skips the detail read for an id the store holds open (T350)."""
    return bool(getattr(provider, "reads_known_ids", False))


def _tally_pending(summary: ScanSummary, snapshot: BoardSnapshot) -> None:
    """T354e: fold one board's pending outcomes into the run's funnel counts.

    Called AFTER the apply COMMITTED (fix round 1): a rolled-back board's records
    survive in the table, so its healed/dropped/gone/expired were never
    reconciled and must not be counted. The retry GETs were SENT either way, so
    `pending_retry_gets` is folded before the apply, beside the throttle
    accounting — see the call site. Boards a lane's apply writes are not in this
    count — the scan's own boards only.
    """
    for outcome in snapshot.pending_outcomes:
        if outcome.disposition == "healed":
            summary.pending_healed += 1
        elif outcome.disposition == "failed":
            summary.pending_failed += 1
        elif outcome.disposition == "deferred":
            summary.pending_deferred += 1
        elif outcome.disposition == "gone":
            summary.pending_gone += 1
        elif outcome.disposition == "expired":
            summary.pending_expired += 1
        else:
            summary.pending_dropped += 1


def _gates_listings(provider: Provider) -> bool:
    """Whether the provider discards rows through the listing gate before storing them (T355)."""
    return bool(getattr(provider, "gates_listings", False))


def _retries_pending(provider: Provider | None) -> bool:
    """Whether the provider retries pending details from the stored listing row (T354)."""
    return bool(getattr(provider, "retries_pending", False))


def _known_posting_ids(engine: Engine, company_id: int) -> frozenset[str]:
    """One board's open ids, read when the board is handed to the pool (T350 item 1).

    Read then, not for the whole fleet at scan start, so the resident sets are those of the
    boards in flight. The set is the one a scan-start read would have built: only a board's own
    apply changes its open postings, and that apply runs after this board's fetch. Company index,
    as `scan/apply._process_missing` reads it: `open_as_filter` keeps `status` out of index
    selection.
    """
    with engine.connect() as conn:
        return frozenset(
            str(posting_id)
            for posting_id in conn.execute(
                select(postings.c.provider_posting_id).where(
                    postings.c.company_id == company_id, open_as_filter()
                )
            ).scalars()
        )


@dataclass(frozen=True)
class _SweepFacts:
    """What `scan/sweep.released_after` needs about the armed boards, read once per scan."""

    started_at: datetime  # the run's own start: the watermark a drained listing records
    night: int
    windows: dict[int, BoardWindow]
    slots: dict[int, int]
    guarded: frozenset[int]
    sweep_undrained: frozenset[int]  # its newest full listing ended `partial` or `failed`
    undrained_last: frozenset[int]  # ... and that listing is its newest scan of any kind
    holds_open: frozenset[int]  # the store holds an open posting of it (a head scan's known set)
    listing_runs: dict[int, int | None]  # its latest full enumeration's date runs (D-715)


def _sweep_facts(
    conn: Connection, armed: frozenset[str], run_id: int, nights: int
) -> _SweepFacts:
    """For every watched board of an armed provider: its `board_windows` row; from its latest
    `complete` board scan of an EARLIER run its listing pages (the sweep's cost) and whether the
    empty guard refused it; and whether its newest full listing of an earlier run ended `partial`
    or `failed`, and if so whether that listing is also its newest scan; the date runs its latest
    full listing that enumerated (`listing_pages` set, whatever its status, so a head prefix never
    stands in for it) recorded, NULL for a facet split; and whether it holds an open posting.

    Those scans, but for "its newest scan", are `pipeline_scan` rows only, the rows T334's guarded
    streak counts
    (`pipeline/death_probe.guarded_for_the_drain`): a standalone `boardwatch scan` that answered
    non-empty, or a standalone sweep that failed, must not move a guarded board onto a window or
    a head scan, which would break the streak the death probe waits for.

    Every watched board, not the scan's selection, so a board's sweep night is the fleet's and a
    `--company` scan or a continued one staggers it as the nightly does. Earlier runs only, and the
    night from the run's own `started_at`, so a continued scan (T353) decides each board it has
    left exactly as the killed attempt would have.
    """
    started_at = conn.execute(select(runs.c.started_at).where(runs.c.id == run_id)).scalar_one()
    rows = conn.execute(
        select(companies.c.id, companies.c.provider).where(
            companies.c.watched.is_(True), companies.c.provider.in_(sorted(armed))
        )
    ).all()
    ids = [int(row.id) for row in rows]
    windows = {
        int(r.company_id): BoardWindow(
            str(r.board_url), str(r.gate_key), r.released_through, r.swept_through
        )
        for r in conn.execute(select(board_windows).where(board_windows.c.company_id.in_(ids)))
    }
    last = latest_complete_listings(conn, ids, run_id)
    earlier = (
        board_scans.c.company_id.in_(ids),
        board_scans.c.scan_kind == "board",
        board_scans.c.pipeline_scan.is_(True),
        board_scans.c.run_id < run_id,
    )
    # The newest scan of ANY kind, standalone included: a window or head a standalone scan read
    # after a failed nightly sweep is the night between (D-722), so the next scan sweeps. Read
    # from nightly rows alone, a board scanned only standalone after that sweep never swept again.
    newest = (
        select(func.max(board_scans.c.id))
        .where(
            board_scans.c.company_id.in_(ids),
            board_scans.c.scan_kind == "board",
            board_scans.c.run_id < run_id,
        )
        .group_by(board_scans.c.company_id)
    )
    newest_full = (
        select(func.max(board_scans.c.id))
        .where(*earlier, *FULL_LISTING)
        .group_by(board_scans.c.company_id)
    )
    newest_ids = set(conn.execute(newest).scalars())
    undrained = {
        int(r.company_id): int(r.id) in newest_ids
        for r in conn.execute(
            select(board_scans.c.id, board_scans.c.company_id).where(
                board_scans.c.id.in_(newest_full), board_scans.c.status.in_(("partial", "failed"))
            )
        )
    }
    enumerated = (
        select(func.max(board_scans.c.id))
        .where(*earlier, *FULL_LISTING, board_scans.c.listing_pages.is_not(None))
        .group_by(board_scans.c.company_id)
    )
    listing_runs = {
        int(r.company_id): r.listing_runs
        for r in conn.execute(
            select(board_scans.c.company_id, board_scans.c.listing_runs).where(
                board_scans.c.id.in_(enumerated)
            )
        )
    }
    holds_open = frozenset(
        int(company_id)
        for company_id in conn.execute(
            select(postings.c.company_id)
            .where(postings.c.company_id.in_(ids), open_as_filter())
            .distinct()
        ).scalars()
    )
    costs: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        pages = last[row.id].listing_pages if row.id in last else None
        costs[str(row.provider)].append((int(row.id), int(pages or 1)))
    slots: dict[int, int] = {}
    for provider_costs in costs.values():
        slots.update(sweep_slots(provider_costs, nights))
    return _SweepFacts(
        started_at=started_at,
        night=night_of(started_at),
        windows=windows,
        slots=slots,
        guarded=frozenset(cid for cid, r in last.items() if r.empty_guarded),
        sweep_undrained=frozenset(undrained),
        undrained_last=frozenset(cid for cid, last_scan in undrained.items() if last_scan),
        holds_open=holds_open,
        listing_runs=listing_runs,
    )


def _carry_settled(
    engine: Engine,
    summary: ScanSummary,
    company_rows: Sequence[Any],
    resume: ResumePoint,
    finish: bool,
    board_errors: dict[int, str],
) -> set[str]:
    """Count the boards a continued run already committed into this attempt's summary, so the
    run's final counts cover the whole scan, and return their providers.

    Read back from each board's own `board_scans` row and the events it wrote, exactly as the
    fetch loop below would have counted them, error lines included. What the killed attempt kept
    only in memory is not recoverable: its fetch cost, throttle retries and gated-listing counts
    cover this attempt alone. `postings_seen` reads `postings_listed`, which counts a snapshot's
    rows before the apply collapses a repeated id, so a board that served one twice counts it
    twice here.
    """
    slugs = {int(row.id): (str(row.slug), str(row.provider)) for row in company_rows}
    for board in resume.settled:
        slug, _ = slugs[board.company_id]
        summary.companies += 1
        summary.postings_seen += board.postings_listed
        if board.empty_guarded:
            summary.empty_complete_guarded.append(slug)
        if board.status == "complete":
            summary.complete += 1
        elif board.status == "partial":
            summary.partial += 1
        elif board.status == "unchanged":
            summary.unchanged += 1
        elif board.status == "head":
            summary.head += 1
        else:
            summary.failed += 1
            if not finish:
                board_errors[board.company_id] = f"{slug}: {board.error}"
            else:
                summary.errors.append(f"{slug}: {board.error}")
    with engine.connect() as conn:
        events = settled_event_counts(conn, resume.run_id, [b.company_id for b in resume.settled])
    summary.new += events["new"]
    summary.closed += events["closed"]
    summary.reopened += events["reopened"]
    return {slugs[board.company_id][1] for board in resume.settled}


def _scan_body(
    engine: Engine,
    settings: Settings,
    fetcher: Fetcher,
    providers: dict[str, Provider],
    scoped: bool,
    summary: ScanSummary,
    company_rows: Sequence[Any],
    active_run_id: int,
    finish: bool,
    console: Console | None = None,
    *,
    gate_inputs: _GateInputs | None = None,
    gate_key: str = LISTING_GATE_OFF_KEY,
    resume: ResumePoint | None = None,
) -> ScanSummary:

    board_errors: dict[int, str] = {}
    settled_providers: set[str] = set()
    if resume is not None:
        # T353: the boards this run already committed are counted, never fetched again.
        settled_providers = _carry_settled(
            engine, summary, company_rows, resume, finish, board_errors
        )
        settled = {board.company_id for board in resume.settled}
        company_rows = [row for row in company_rows if row.id not in settled]
    progress = StageProgress(
        "scan", sum(row.provider in providers for row in company_rows), console=console
    )
    work: list[tuple[Any, Provider, BoardRequest]] = []
    listing_gate = None if gate_inputs is None else build_listing_gate(*gate_inputs)
    armed = armed_providers(settings)
    for name in sorted(set(settings.head_scan_providers) - armed):
        summary.errors.append(f"head_scan_providers: {name!r} has no head scan; ignored")
    nights = settings.full_sweep_nights
    with engine.connect() as conn:
        sweep = _sweep_facts(conn, armed, active_run_id, nights) if armed else None
        for row in company_rows:
            prov = providers.get(row.provider)
            if prov is None:
                summary.errors.append(f"{row.slug}: unknown provider {row.provider!r}")
                continue
            try:
                url = prov.board_url(row.slug)
            except Exception as exc:  # a malformed stored slug is one board, not the run
                summary.errors.append(f"{row.slug}: invalid board target: {exc}")
                summary.failed += 1
                # ATTEMPTED, because it produced a `failed` outcome: leaving it out of
                # `companies` made the report self-contradictory (outcomes > scanned) and
                # under-counted runs.boards_attempted. The unknown-provider branch above
                # deliberately records neither — a config error was never attempted.
                summary.companies += 1
                progress.advance(item=row.slug)
                continue
            window, head = None, False
            if sweep is not None and row.provider in armed:
                # T340/T348: an armed board sends no validator, sweep, window or head. A 304 on a
                # sweep would skip its miss counting, and a window's or a head's is not the board's.
                validators = None
                # A board unwatched since it was selected has no slot: it lists in full.
                if row.id in sweep.slots:
                    facts: dict[str, Any] = dict(
                        board_url=url, gate_key=gate_key,
                        night=sweep.night, slot=sweep.slots[row.id], nights=nights,
                        guarded=row.id in sweep.guarded,
                        sweep_undrained=row.id in sweep.sweep_undrained,
                        undrained_last=row.id in sweep.undrained_last,
                    )
                    if row.provider in WINDOW_PROVIDERS:
                        window = released_after(sweep.windows.get(row.id), **facts)
                    else:
                        head = head_scan(
                            sweep.windows.get(row.id), **facts,
                            holds_open=row.id in sweep.holds_open,
                            listing_runs=sweep.listing_runs.get(row.id),
                        )
            else:
                # T355: a gating provider's validator is sent only under the gate it was learned
                # under, so a 304 never hides rows a new gate would keep.
                validators = get_validators(
                    conn, url, max_age=timedelta(hours=settings.validator_max_age_hours),
                    gate_key=gate_key if _gates_listings(prov) else None,
                )
            work.append(
                (
                    row,
                    prov,
                    BoardRequest(
                        provider=row.provider, slug=row.slug, url=url, validators=validators,
                        # Loaded when the board is handed to the pool (`_submit_ready`), T350.
                        detail_budget=settings.detail_fetch_budget,
                        listing_gate=listing_gate,
                        released_after=window,
                        head_scan=head,
                    ),
                )
            )
    summary.companies += len(work)
    summary.providers = len({row.provider for row, _, _ in work} | settled_providers)

    # Explicit lifecycle rather than `with ThreadPoolExecutor(...) as pool:`, and the ONLY
    # reason is `cancel_futures`. The context manager shuts down with `wait=True` and no
    # cancellation, so aborting out of the loop below left every QUEUED board still to be
    # fetched — under the scan lock, for as long as the rest of the fleet takes. On the live
    # 288-board fleet a Ctrl-C at board 3 meant waiting out 285 more, which is why an operator
    # pressing it twice (and killing the process mid-write) was the realistic outcome. The
    # ready queue below now caps the pool's backlog at `scan_workers`, so what this cancels is
    # small — but it is still the difference between dropping the backlog and fetching it.
    #
    # `BaseException`, not `Exception`: a per-board `Exception` is caught inside the loop and
    # can never abort it, so the only things that reach here are `KeyboardInterrupt` and
    # `SystemExit` — catching `Exception` would guard nothing at all. In-flight fetches are
    # still waited for (`wait=True`): they hold a live HTTP connection, and abandoning one
    # would leak it. Only the queue is dropped.
    pool = ThreadPoolExecutor(max_workers=settings.scan_workers)
    cap = settings.board_deadline_seconds
    # Futures given up on at `board_deadline_seconds` (T192). Their threads still occupy pool
    # workers, so they are counted against the slots below — otherwise a board submitted into
    # that worker would queue, and its deadline clock, started at submit, would run while it
    # had not started. They leave this map as their threads end, and only then release their
    # host (T192b): the thread may still hold, or be about to take, `Fetcher`'s per-host lock,
    # and a same-host board handed out before then would only queue at that lock, be failed at
    # its own cap without sending a request, and fetch anyway once the lock came free.
    # Keyed to (host, start, slug, provider). The provider's `max_boards_in_flight` count (T323)
    # is held with the host and released with it. A thread ends by itself within about one fetch
    # deadline of its cap, because `fetch_board_job` runs it under the same deadline (T192c); one
    # still running past that is reported once, below, so a stall that escapes every clock shows.
    abandoned: dict[Future[BoardSnapshot], tuple[str, float, str, str]] = {}
    grace = settings.fetch_deadline_seconds
    reported: set[Future[BoardSnapshot]] = set()
    # Boards failed at their cap and not yet recorded (T248), keyed to (row, request, the seconds
    # the cap charged). Each is recorded when its thread ends, so the cap's verdict carries the
    # counts its provider took; one whose thread has not ended when the scan has nothing else left
    # to wait on is recorded then, without them — waiting on it is the stall the cap exists to end.
    unrecorded: dict[Future[BoardSnapshot], tuple[Any, BoardRequest, float]] = {}
    try:
        last_busy = _read_host_busy(engine, console)
        queues = host_queues(
            work, None if last_busy is None else last_busy.seconds, settings.per_host_delay_seconds
        )
        if console is not None:
            console.print(_host_order_note(last_busy, queues), markup=False)
        summary.dispatch_started = time.monotonic()
        prov_of = {row.id: prov for row, prov, _ in work}
        # Once a board: every dispatch below asks which groups are still queued.
        group_by_id = {row.id: _throttle_group(prov, request) for row, prov, request in work}
        busy: set[str] = set()
        in_flight: Counter[str] = Counter()  # boards per provider, for `max_boards_in_flight`
        future_map: dict[Future[BoardSnapshot], tuple[Any, BoardRequest, str, float]] = {}

        # T560. `held`: refused boards waiting for their second try, by company id. `retrying`:
        # the second tries under way, each with the first answer it is compared with. A group
        # takes a second try only while none of its boards is queued or in flight.
        held: dict[int, _Held] = {}
        retrying: dict[Future[BoardSnapshot], _Held] = {}
        abandoned_ids: dict[Future[BoardSnapshot], int] = {}  # `abandoned`'s company ids
        tail_end: float | None = None  # set once no first try is left anywhere

        def _release(host: str, provider: str) -> None:
            busy.discard(host)
            in_flight[provider] -= 1

        def _submit(prov: Provider, row: Any, request: BoardRequest) -> Future[BoardSnapshot]:
            updates: dict[str, Any] = {}
            if _reads_known_ids(prov):
                updates["known_posting_ids"] = _known_posting_ids(engine, row.id)
            if _retries_pending(prov):
                # T354: the board's pending-detail records at dispatch, beside its
                # known ids — a record written by an earlier board cannot be this
                # board's, and only this board's apply changes its own.
                updates["pending_details"] = load_pending_details(engine, row.id)
            if updates:
                request = request.model_copy(update=updates)
            # ONE instant for both halves of the cap: this loop's `wait` and the thread's
            # own clock inside `Fetcher` (T192c).
            start = time.monotonic()
            future = pool.submit(fetch_board_job, prov, fetcher, request, start + cap, cap)
            future_map[future] = (row, request, host_key(request.url), start)
            return future

        def _submit_ready() -> None:
            nonlocal tail_end
            for ended in [f for f in abandoned if f.done()]:
                host, _, _, provider = abandoned.pop(ended)
                _release(host, provider)
            for row, prov, request in take_ready(
                queues, busy, settings.scan_workers - len(future_map) - len(abandoned), in_flight
            ):
                _submit(prov, row, request)
            # T560: second tries, after first tries have had the free workers.
            if tail_end is None and not any(queues) and future_map.keys() <= retrying.keys():
                tail_end = time.monotonic() + RETRY_TAIL_SECONDS
            if not held or (tail_end is not None and time.monotonic() >= tail_end):
                return
            running = [entry[0].id for entry in future_map.values()]
            running += [row_id for f, row_id in abandoned_ids.items() if f in abandoned]
            blocked = {group_by_id[row_id] for row_id in running}
            blocked |= {group_by_id[row.id] for queue in queues for row, _, _ in queue}
            # Fewest requests first: more boards are read again inside the tail.
            for key, first in sorted(
                held.items(), key=lambda item: item[1].snapshot.fetch_requests or 0
            ):
                if settings.scan_workers - len(future_map) - len(abandoned) <= 0:
                    break
                group = group_by_id[key]
                host = host_key(first.request.url)
                limit = getattr(first.prov, "max_boards_in_flight", None)
                if group in blocked or host in busy:
                    continue
                if limit is not None and in_flight[first.request.provider] >= limit:
                    continue
                blocked.add(group)
                busy.add(host)
                in_flight[first.request.provider] += 1
                del held[key]
                retrying[_submit(first.prov, first.row, first.request)] = first
                summary.retried += 1

        def _account(request: BoardRequest, snapshot: BoardSnapshot) -> None:
            """What one TRY cost: its requests were sent, whichever answer is applied."""
            # Accounted BEFORE the apply, and outside its try: the fetch already cost the run
            # its seconds whether or not the apply then succeeds, and attributing cost only to
            # boards that applied cleanly would hide the expensive failures.
            # Accounted here, beside the fetch cost and for the same reason: the throttle
            # cost the run its retries whether or not the apply then succeeded.
            summary.throttle_retries += snapshot.throttle_retries or 0
            # T354e fix 2: retry GETs were SENT whether or not the apply then
            # succeeds, so they are counted here, before it. The DISPOSITIONS
            # are tallied only after the apply commits (below): a rolled-back
            # board's records survive, so its heals and drops never reconciled.
            summary.pending_retry_gets += snapshot.pending_retry_gets
            cost = summary.fetch_cost.setdefault(request.provider, ProviderFetchCost())
            if snapshot.fetch_seconds is None:
                cost.untimed += 1
            else:
                cost.seconds += snapshot.fetch_seconds

        def _settle(row: Any, request: BoardRequest, snapshot: BoardSnapshot) -> None:
            """Apply one board's answer and count it: once per board."""
            summary.fetch_cost[request.provider].boards += 1
            _record_gated(settings, summary, row.slug, request.provider, snapshot)
            if snapshot.throttle_exhausted:
                summary.throttle_exhausted.append(row.slug)
            try:
                result = apply_board(
                    engine, snapshot, row.id, active_run_id, pipeline_scan=not finish,
                    gate_key=gate_key,
                    watermark_at=(
                        sweep.started_at
                        if sweep is not None and request.provider in armed else None
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - one board's apply must not abort the scan
                # A single board's apply failing — a data quirk tripping a DB constraint, as a
                # duplicate Workable shortcode did — must cost that board its reach and nothing
                # else, the same isolation the fetch path above already gives and the "additive
                # breadth never fails the run" rule the lanes follow. apply_board's transaction
                # has rolled back, so no partial rows survive; the next board opens a fresh one.
                summary.failed += 1
                summary.errors.append(f"{row.slug}: apply failed: {exc!r}")
                progress.advance(item=row.slug)
                return
            # T354e fix 2: the apply committed, so this board's pending
            # dispositions reconciled — tally them now (the GETs were
            # already counted above, before the apply).
            _tally_pending(summary, snapshot)
            if result.empty_complete_guarded:
                summary.empty_complete_guarded.append(row.slug)
            summary.postings_seen += result.listed
            summary.new += result.new
            summary.closed += result.closed
            summary.reopened += result.reopened
            if result.status == "complete":
                summary.complete += 1
            elif result.status == "partial":
                summary.partial += 1
            elif result.status == "unchanged":
                summary.unchanged += 1
            elif result.status == "head":
                summary.head += 1
            else:
                summary.failed += 1
                if not finish:
                    board_errors[row.id] = f"{row.slug}: {snapshot.error}"
                else:
                    summary.errors.append(f"{row.slug}: {snapshot.error}")
            progress.advance(item=row.slug)

        # Never empty while work remains: a host is in `busy`, and a provider counted in
        # `in_flight`, only while one of its boards is in flight, so an empty `future_map` means
        # an empty `busy` and zero in flight for every provider, which means every non-empty queue
        # is offerable (a `max_boards_in_flight` is at least 1, so a provider with nothing in
        # flight is never at its cap). That is what makes the loop below terminate having
        # submitted each board exactly once, without a separate "anything left?" condition.
        # A held board (T560) adds one dispatch at most, its second try is never held, and
        # once no first try is left the tail's end applies whatever is still held, so it
        # cannot keep the loop alive: it is offered when its group is idle, and until then the
        # loop waits on the future that blocks the group, or on the tail's end.
        # The one exception is abandoned threads, which hold a worker, their host AND their
        # provider's count (a board in flight, just no longer ours): `future_map` can then be
        # empty with work queued, and the loop waits on those threads to free a worker, a host
        # or a provider slot.
        _submit_ready()
        while future_map or unrecorded or held or (abandoned and any(queues)):
            now = time.monotonic()
            # only cap-failed boards' threads are left
            idle = not future_map and not any(queues) and not held
            due = [start + cap for *_, start in future_map.values()]
            due += [
                start + cap + grace for f, (_, start, *_) in abandoned.items() if f not in reported
            ]
            if held and tail_end is not None:
                due.append(tail_end)
            timeout = 0.0 if idle else (max(0.0, min(due) - now) if due else None)
            done, _ = wait(
                future_map.keys() | abandoned.keys() | unrecorded.keys(),
                timeout=timeout, return_when=FIRST_COMPLETED,
            )
            now = time.monotonic()
            for f, (_, start, slug, _) in abandoned.items():
                if f not in reported and not f.done() and now - start >= cap + grace:
                    # What gets here escaped every clock in `Fetcher`: a peer trickling
                    # response HEADERS under the per-operation read timeout, or work that never
                    # goes through it. Reported, not crashed on; the wait on it stays unbounded,
                    # because the thread cannot be interrupted.
                    reported.add(f)
                    summary.errors.append(
                        f"scan: abandoned worker still running after {cap + grace:g}s: {slug}"
                    )
            # A board still running at its deadline is failed HERE and its thread abandoned: the
            # thread cannot be interrupted, so it finishes or dies on the fetch deadline, and its
            # snapshot — whenever it arrives — is never applied; only its counts ride on the
            # cap's verdict (T248). `.done()`, not `in done`: a board
            # that finished after `wait()` returned is not in `done` but is not overdue either;
            # it stays in `future_map`, and the next `wait()` hands it back at once (T192b).
            overdue = {
                f for f, (*_, start) in future_map.items()
                if not f.done() and now - start >= cap
            }
            # A cap-failed board's thread that ended is in `done`: `unrecorded` is in the wait set.
            for future in dict.fromkeys([*done, *overdue, *(unrecorded if idle else ())]):
                if future in unrecorded:
                    _submit_ready()  # its worker and host are free if its thread ended
                    row, request, seconds = unrecorded.pop(future)
                    snapshot = board_deadline_snapshot(
                        request.url, cap, seconds, counts_from=_returned(future),
                        released_after=request.released_after, head_scan=request.head_scan,
                    )
                # Not ours any more: an abandoned thread ended, so its worker and host are free
                # again. Keyed on `future_map` rather than `abandoned`, which `_submit_ready`
                # prunes.
                elif future not in future_map:
                    _submit_ready()
                    continue
                else:
                    row, request, host, start = future_map.pop(future)
                    # Released and refilled BEFORE the apply, which is serial and holds the
                    # writer: the pool used to carry the whole fleet as backlog, so a worker never
                    # idled while the coordinator wrote. Refilling only after the batch applied
                    # would hand that back and idle a worker for every apply. An overdue board's
                    # host and provider slot are NOT released: they stay held until the abandoned
                    # thread ends.
                    if future in overdue:
                        # before the refill: its worker is not handed out
                        abandoned[future] = (host, start, row.slug, request.provider)
                        abandoned_ids[future] = row.id
                    else:
                        _release(host, request.provider)
                    _submit_ready()
                    if future in overdue:
                        unrecorded[future] = (row, request, now - start)  # recorded above, later
                        continue
                    try:
                        snapshot = future.result()
                    except Exception as exc:  # providers map failures; belt-and-braces
                        snapshot = BoardSnapshot(
                            status="failed", postings=[], url=request.url,
                            observed_validators=None, error=f"unexpected worker error: {exc}",
                            released_after=request.released_after, head_scan=request.head_scan,
                        )
                _account(request, snapshot)
                first = retrying.pop(future, None)
                if first is None:
                    if (
                        snapshot.throttle_exhausted
                        and not snapshot.capped
                        and group_by_id[row.id] is not None
                    ):
                        held[row.id] = _Held(row, prov_of[row.id], request, snapshot)
                        _submit_ready()
                        continue
                elif _worth(snapshot) < _worth(first.snapshot):
                    request, snapshot = first.request, first.snapshot
                else:
                    summary.retried_better += _worth(snapshot) > _worth(first.snapshot)
                _settle(row, request, snapshot)
            if held and tail_end is not None and time.monotonic() >= tail_end:
                for first in held.values():
                    summary.retry_not_asked += 1
                    _settle(first.row, first.request, first.snapshot)
                held.clear()
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        # Not joined: every board is collected, so the only threads left are abandoned ones, and
        # waiting on them is the stall the board deadline exists to end. The interpreter still
        # joins pool threads at exit; the fetch deadline is what bounds that.
        pool.shutdown(wait=False)

    progress.finish()
    if (summary.retried or summary.retry_not_asked) and console is not None:
        console.print(
            f"scan: asked {summary.retried} refused board(s) again, "
            f"{summary.retried_better} came back better; {summary.retry_not_asked} not asked "
            "again",
            markup=False,
        )
    with engine.connect() as conn:
        if board_errors:
            summary.dead_boards = dead_for_three_scans(conn, active_run_id)
            summary.silent_boards = silent_boards(conn, active_run_id, utcnow())
        summary.open_postings = int(
            conn.execute(
                select(func.count()).select_from(postings).where(postings.c.status == "open")
            ).scalar_one()
        )
    # T354e: the open pending records left after this scan, read from the table on a
    # fresh connection — every board's reconcile has committed by now, so the count
    # describes the store, not the tally above.
    summary.pending_open = count_pending_records(engine)
    collapsed = {b.company_id for b in summary.dead_boards}
    collapsed |= {b.company_id for b in summary.silent_boards}
    summary.errors.extend(note for cid, note in board_errors.items() if cid not in collapsed)
    if summary.newly_dead:
        summary.errors.insert(0, dead_boards_alert(summary.newly_dead))
    # First of all: the morning report prints only the first few lines.
    if summary.silent_boards:
        summary.errors.insert(0, silent_boards_alert(summary.silent_boards))
    outage = is_systemic_scan_outage(
        attempted=summary.companies,
        complete=summary.complete,
        unchanged=summary.unchanged,
        partial=summary.partial,
        head=summary.head,
    )
    # A `failed` row whose errors_json is `[]` cannot answer why it failed. Every board in an
    # outage now failed outright and wrote its own error line, so this sentence is the run-level
    # account rather than the only one. Recorded ONLY when `finish`, because that is exactly
    # when this caller owns the terminal status. Under `boardwatch run` the pipeline owns it
    # and appends the same sentence to its own error list, so appending here too would write
    # one event onto one row twice — the duplication this function's per-board errors are
    # already careful to avoid.
    if outage and finish:
        summary.errors.append(systemic_scan_outage_reason(summary.companies))
    elif finish:
        # The degraded half, and it exists because narrowing the predicate above moved this
        # caller from `failed`-with-a-reason to `ok`-with-NOTHING. The five live instances of
        # the partial-only shape (runs 23/26/31/36/37) were all STANDALONE scans — every one
        # carries `corpus_evaluated IS NULL`, and two ingested 879 and 344 postings — so the
        # pipeline-side alert `run_pipeline` raises cannot see any of them. A run that stops
        # being fatal must not become silent, which is `degraded_scan_alert`'s own rule.
        #
        # Gated on `finish` for exactly the reason the outage sentence above is: under
        # `boardwatch run` the scan is called with `finish=False` and the pipeline appends its
        # own copy, so recording here too would write one event onto one row twice.
        degraded = degraded_scan_alert(
            summary.companies, summary.complete, summary.unchanged, summary.partial,
            summary.head,
        )
        if degraded is not None:
            summary.errors.append(degraded)
    summary.host_cost = fetcher.host_costs()
    finalize_run(
        engine, active_run_id,
        boards_attempted=summary.companies,
        boards_complete=summary.complete,
        boards_partial=summary.partial,
        boards_unchanged=summary.unchanged,
        boards_head=summary.head,
        boards_failed=summary.failed,
        postings_seen=summary.postings_seen,
        new_count=summary.new,
        closed_count=summary.closed,
        reopened_count=summary.reopened,
        errors=summary.errors,
        finished=finish,
        # CLAUDE.md's fail-safe table: "systemic outage => fatal". `run_pipeline` already
        # classifies this exact state as fatal via the same `is_systemic_scan_outage`
        # predicate (D-037), so the SAME event can never record `ok` under `boardwatch scan`
        # and `failed` under `boardwatch run`.
        status=RUN_FAILED if outage else RUN_OK,
    )
    # T360. A COMPLETE pipeline scan is one that reached its counts (`finalize_run`, the point
    # `scan_manifests.scan_finalized_at` marks) and measured the whole fleet: not a standalone
    # scan (`finish`), not a scoped one, not a continued one (its `Fetcher` saw only the boards
    # after the kill) and not a systemic outage (every request failed fast, so the costs say
    # nothing about a normal night). Anything else leaves the earlier record to order the next.
    if not finish and resume is None and not scoped and not outage:
        _write_host_busy(engine, active_run_id, summary.host_cost, console)
    return summary
