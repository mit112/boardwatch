"""Fetch-only worker job (D16): workers have no DB access in either direction.

This module must never import boardwatch.store (lint-enforced). The thread
pool runs exactly this function; everything stateful happens in the
coordinator, serially.
"""

from __future__ import annotations

from datetime import datetime
from time import perf_counter

from boardwatch.core.models import BoardRequest, BoardSnapshot, PendingDetailOutcome
from boardwatch.core.politeness import Fetcher
from boardwatch.providers.base import Provider


def fetch_board_job(
    provider: Provider, fetcher: Fetcher, request: BoardRequest, deadline_at: float, cap: float
) -> BoardSnapshot:
    """Fetch one board, and record how long the FETCH took.

    Timed here rather than in the coordinator because this is the one seam every scanned
    board passes through, and because the coordinator sees boards only as they complete,
    where the gap between two completions is a function of `scan_workers`, not of either
    board. `perf_counter` rather than `utcnow`: this is a duration, and a wall-clock
    subtraction is wrong across an NTP step.

    A provider that maps its own failure into a `failed` snapshot is still timed — a board
    that spends 30 s timing out cost the run those 30 s, and attributing it only on success
    would make the expensive failures invisible.

    `deadline_at` is the coordinator's own `board_deadline_seconds` instant for this board, passed
    in rather than recomputed so the thread's clock and the coordinator's agree (T192c): once the
    coordinator has failed the board, every further request of this thread fails at once.

    That clock ends the thread AT the cap, so the thread can return before the coordinator looks,
    which it did on a loaded macOS runner (T228); its snapshot is then the provider's account of
    the clock's failures — "20 failed", or a `partial` the coordinator would apply. A board the
    clock cut short returns the cap's verdict instead, so it reads the same whichever side sees
    the cap first.
    """
    started = perf_counter()
    with fetcher.under_deadline(deadline_at, cap) as clock:
        snapshot = provider.fetch_board(fetcher, request)
    if clock.tripped:
        snapshot = board_deadline_snapshot(
            request.url, cap, counts_from=snapshot, released_after=request.released_after,
            head_scan=request.head_scan,
        )
    return snapshot.model_copy(update={
        "fetch_seconds": perf_counter() - started,
        "fetch_requests": clock.requests,
        "request_seconds": clock.request_seconds,
        "detail_fetches": clock.details,
    })


#: The provider's COUNTS a cap-failed board keeps (T248): what it listed, what it deferred and
#: what the throttle cost it, and what its requests cost (T343). Never its postings, validators or
#: status — the verdict is the cap's.
_CARRIED_COUNTS = (
    "board_reported_total", "board_enumerated", "detail_deferred", "board_total_censored",
    "throttle_retries", "throttle_exhausted", "fetch_requests", "request_seconds", "detail_fetches",
    "pending_retry_gets",
    # T354: a board its cap cut still records the pending outcomes it reached — the
    # records it opened are real acquisition state, and dropping them would re-lose the
    # row the whole mechanism exists to keep.
    "pending_outcomes",
)


def board_deadline_snapshot(
    url: str,
    cap: float,
    fetch_seconds: float | None = None,
    *,
    counts_from: BoardSnapshot | None = None,
    released_after: datetime | None = None,
    head_scan: bool = False,
) -> BoardSnapshot:
    """The verdict on a board `board_deadline_seconds` cut short, for both halves of the cap:
    the coordinator failing it at the cap, and its own thread cut short by the same clock.

    `counts_from` is the provider's own snapshot of that board, when there is one: its counts
    ride on the verdict (T248), because replacing them left a board failed at its cap with no
    listing size and no throttle counts, so it could not be measured afterwards. `released_after`
    is the request's window (T348), so a window failed at its cap still reads as a window, and
    `head_scan` the request's head scan (T340) for the same reason.
    """
    counts = {} if counts_from is None else {k: getattr(counts_from, k) for k in _CARRIED_COUNTS}
    # T354 review round 3: a cap-failed board keeps NO postings, so a carried
    # `healed` outcome would delete its pending record while the healed posting
    # is never stored — and a carried `dropped` would delete on a board that was
    # not fully read. Only outcomes that never needed the snapshot's postings
    # (`failed`/`deferred` upserts and the `gone`/`expired` deletes, each a fact
    # about the record itself) ride on the cap's verdict.
    #
    # Fix round 2, defect 2: a stripped `healed` outcome for a record LISTED
    # tonight is not dropped silently — it carries a `deferred` outcome instead
    # (tonight's listing row and sighting, counters unchanged), exactly like the
    # provider's other listed arms. Without it the record keeps its stale stored
    # path, and next night's unlisted retry at that path reads `gone` and deletes
    # a live record. An unlisted stripped heal carries nothing, as before;
    # `dropped` stays stripped.
    if "pending_outcomes" in counts:
        listed_ids = counts_from.listed_ids if counts_from is not None else frozenset()
        carried: list[PendingDetailOutcome] = []
        for outcome in counts["pending_outcomes"]:
            if outcome.disposition == "dropped":
                continue
            if outcome.disposition == "healed":
                if outcome.provider_posting_id in listed_ids:
                    carried.append(
                        PendingDetailOutcome(
                            provider_posting_id=outcome.provider_posting_id,
                            listing=outcome.listing,
                            kind=outcome.kind,
                            first_seen_at=outcome.first_seen_at,
                            last_seen_at=outcome.last_seen_at,
                            failed_nights=outcome.failed_nights,
                            last_tried_at=outcome.last_tried_at,
                            last_status=outcome.last_status,
                            disposition="deferred",
                        )
                    )
                continue
            carried.append(outcome)
        counts["pending_outcomes"] = tuple(carried)
    return BoardSnapshot(
        status="failed", postings=[], url=url, observed_validators=None,
        error=f"board deadline {cap:g}s exceeded", fetch_seconds=fetch_seconds,
        released_after=released_after, head_scan=head_scan, capped=True, **counts,
    )
