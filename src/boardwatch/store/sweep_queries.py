"""What T340's sweep schedule (`scan/coordinator._sweep_facts`) and its arming report
(`reports/arming.py`) read from the store. Reads only."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Connection, and_, case, func, select

from boardwatch.store.tables import board_scans, companies, posting_events, postings, runs

#: A board scan that listed the whole board: neither a window (T348) nor a head scan (T340).
FULL_LISTING = (board_scans.c.released_after.is_(None), board_scans.c.head_scan.is_(False))


@dataclass(frozen=True)
class CompleteListing:
    """A board's latest `complete` nightly board scan: its listing pages (the sweep's cost) and
    whether the empty guard refused it."""

    listing_pages: int | None
    empty_guarded: bool | None


def latest_complete_listings(
    conn: Connection, company_ids: Collection[int], before_run_id: int | None
) -> dict[int, CompleteListing]:
    """Each board's latest `complete` board scan written by a nightly (`pipeline_scan`), the rows
    T334's guarded streak counts, of a run before `before_run_id` (of any run when None)."""
    where = [
        board_scans.c.status == "complete",
        board_scans.c.company_id.in_(company_ids),
        board_scans.c.scan_kind == "board",
        board_scans.c.pipeline_scan.is_(True),
    ]
    if before_run_id is not None:
        where.append(board_scans.c.run_id < before_run_id)
    latest = select(func.max(board_scans.c.id)).where(*where).group_by(board_scans.c.company_id)
    return {
        int(r.company_id): CompleteListing(r.listing_pages, r.empty_guarded)
        for r in conn.execute(
            select(
                board_scans.c.company_id, board_scans.c.listing_pages, board_scans.c.empty_guarded
            ).where(board_scans.c.id.in_(latest))
        )
    }


def watched_boards(conn: Connection, providers: Collection[str]) -> dict[str, list[int]]:
    """The watched boards of each provider, by company id."""
    boards: dict[str, list[int]] = {provider: [] for provider in providers}
    for row in conn.execute(
        select(companies.c.id, companies.c.provider).where(
            companies.c.watched.is_(True), companies.c.provider.in_(sorted(providers))
        )
    ):
        boards[str(row.provider)].append(int(row.id))
    return boards


@dataclass(frozen=True)
class ProviderRun:
    """One nightly run's board scans of one provider, and the postings it opened and closed."""

    run_id: int
    started_at: datetime
    provider: str
    boards: int
    full: int  # listed in full (a sweep, or every board while the provider is not armed)
    window: int  # a SmartRecruiters `releasedAfter` window (T348)
    head: int  # a head scan (T340)
    failed: int
    # NULL when no board of the run recorded it: rows before the column, never zero.
    listing_pages: int | None
    fetch_requests: int | None
    request_seconds: float | None
    new: int
    closed: int
    reopened: int
    # Reopened on a board this run listed in full: an upper bound on the re-posts a window cannot
    # list (an old release date) that a full listing recovered. One that closed again first is in
    # no count (D-727).
    reopened_full: int


def first_scoped_run(conn: Connection, providers: Collection[str]) -> dict[str, int]:
    """Each provider's first nightly run (not incremental) that read any board of it by window or
    head: the night it was armed. A provider never armed is absent. Reads every board scan (no
    index on the flags); about a second on the 843,695-row live store."""
    return {
        str(r.provider): int(r.run_id)
        for r in conn.execute(
            select(companies.c.provider, func.min(board_scans.c.run_id).label("run_id"))
            .join(companies, companies.c.id == board_scans.c.company_id)
            .join(runs, runs.c.id == board_scans.c.run_id)
            .where(
                board_scans.c.scan_kind == "board",
                board_scans.c.pipeline_scan.is_(True),
                runs.c.incremental.is_(False),
                companies.c.provider.in_(sorted(providers)),
                ~and_(*FULL_LISTING),
            )
            .group_by(companies.c.provider)
        )
    }


def nightly_runs(conn: Connection, since: datetime) -> list[tuple[int, datetime]]:
    """Every finished nightly run (not incremental, with nightly board scans of any provider)
    started at or after `since`, oldest first: the fleet the funnel artifacts and the shared
    week anchor are read from. Walks `board_scans` (no `run_id` index), about a second."""
    return [
        (int(r.id), r.started_at)
        for r in conn.execute(
            select(runs.c.id, runs.c.started_at)
            .where(
                runs.c.incremental.is_(False),
                runs.c.finished_at.is_not(None),
                runs.c.started_at >= since,
                runs.c.id.in_(
                    select(board_scans.c.run_id).where(
                        board_scans.c.scan_kind == "board", board_scans.c.pipeline_scan.is_(True)
                    )
                ),
            )
            .order_by(runs.c.id)
        )
    ]


def run_started_at(conn: Connection, run_id: int) -> datetime:
    started: datetime = conn.execute(
        select(runs.c.started_at).where(runs.c.id == run_id)
    ).scalar_one()
    return started


def provider_runs(
    conn: Connection, providers: Collection[str], since: datetime
) -> list[ProviderRun]:
    """Every finished nightly run started at or after `since` (not incremental, with nightly board
    scans), per provider, oldest first. `new`, `closed` and `reopened` count the run's
    `posting_events` on the boards that run scanned: not a death-probe closure on an unwatched
    board, nor a lane's. `posting_events` has no `run_id` index, so that read walks the table
    (about 30 s on the live store's 2.4 million events)."""
    names = sorted(providers)
    nightly = (
        board_scans.c.scan_kind == "board",
        board_scans.c.pipeline_scan.is_(True),
        runs.c.incremental.is_(False),
        # A nightly still running has saved only some of its boards: counted now, its night
        # would read low and move once it finished (Codex verification round).
        runs.c.finished_at.is_not(None),
        runs.c.started_at >= since,
        companies.c.provider.in_(names),
    )
    scans = conn.execute(
        select(
            board_scans.c.run_id,
            runs.c.started_at,
            companies.c.provider,
            func.count().label("boards"),
            _count(and_(*FULL_LISTING)).label("full"),
            _count(board_scans.c.released_after.is_not(None)).label("window"),
            _count(board_scans.c.head_scan.is_(True)).label("head"),
            _count(board_scans.c.status == "failed").label("failed"),
            func.sum(board_scans.c.listing_pages).label("listing_pages"),
            func.sum(board_scans.c.fetch_requests).label("fetch_requests"),
            func.sum(board_scans.c.request_seconds).label("request_seconds"),
        )
        .join(runs, runs.c.id == board_scans.c.run_id)
        .join(companies, companies.c.id == board_scans.c.company_id)
        .where(*nightly)
        .group_by(board_scans.c.run_id, companies.c.provider)
        .order_by(board_scans.c.run_id, companies.c.provider)
    ).all()
    # Each board the run scanned, its provider and whether it was listed in full.
    scanned: dict[tuple[int, int], tuple[str, bool]] = {}
    for r in conn.execute(
        select(
            board_scans.c.run_id, board_scans.c.company_id, companies.c.provider,
            and_(*FULL_LISTING).label("full"),
        )
        .join(runs, runs.c.id == board_scans.c.run_id)
        .join(companies, companies.c.id == board_scans.c.company_id)
        .where(*nightly)
    ):
        key = (int(r.run_id), int(r.company_id))
        scanned[key] = (str(r.provider), bool(r.full) or scanned.get(key, ("", False))[1])
    run_ids = sorted({run_id for run_id, _ in scanned})
    events: dict[tuple[int, str, str], int] = {}
    if run_ids:
        for run_id, company_id, kind, n in conn.execute(
            select(
                posting_events.c.run_id, postings.c.company_id, posting_events.c.kind,
                func.count(),
            )
            .join(postings, postings.c.id == posting_events.c.posting_id)
            .where(
                posting_events.c.run_id.in_(run_ids),
                posting_events.c.kind.in_(("new", "closed", "reopened")),
            )
            .group_by(posting_events.c.run_id, postings.c.company_id, posting_events.c.kind)
        ):
            board = scanned.get((int(run_id), int(company_id)))
            if board is None:
                continue
            provider, full = board
            kinds = [str(kind)] + (["reopened_full"] if kind == "reopened" and full else [])
            for k in kinds:
                events[(int(run_id), provider, k)] = events.get((int(run_id), provider, k), 0) + n
    return [
        ProviderRun(
            run_id=int(r.run_id),
            started_at=r.started_at,
            provider=str(r.provider),
            boards=int(r.boards),
            full=int(r.full),
            window=int(r.window),
            head=int(r.head),
            failed=int(r.failed),
            listing_pages=None if r.listing_pages is None else int(r.listing_pages),
            fetch_requests=None if r.fetch_requests is None else int(r.fetch_requests),
            request_seconds=None if r.request_seconds is None else float(r.request_seconds),
            new=events.get((int(r.run_id), str(r.provider), "new"), 0),
            closed=events.get((int(r.run_id), str(r.provider), "closed"), 0),
            reopened=events.get((int(r.run_id), str(r.provider), "reopened"), 0),
            reopened_full=events.get((int(r.run_id), str(r.provider), "reopened_full"), 0),
        )
        for r in scans
    ]



def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    """The rows where `condition` holds. Not `func.sum(condition)`: that takes the Boolean type,
    so the driver hands back `True` for any count above zero."""
    return func.sum(case((condition, 1), else_=0))
