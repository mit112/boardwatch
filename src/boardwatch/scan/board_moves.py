"""D-669, D-775, D-804: boards that stopped answering, and opt-in watch repairs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from shlex import join
from urllib.parse import unquote

from sqlalchemy import Connection, Engine, func, or_, select, update

from boardwatch.core.board_urls import UnknownBoardURL, parse_board_target
from boardwatch.core.models import ResponseValidators
from boardwatch.core.politeness import Fetcher, FetchFailure, FetchResult
from boardwatch.core.settings import Settings
from boardwatch.lanes.common_crawl import ATS_CHROME
from boardwatch.providers.base import BoardHealth
from boardwatch.providers.registry import build_providers
from boardwatch.scan.board_migration import MIGRATION_TARGETS, company_key, suggest_migrations
from boardwatch.store.queries import get_watched_companies, upsert_watch
from boardwatch.store.tables import board_scans, companies, postings


@dataclass(frozen=True)
class DeadBoard:
    company_id: int
    provider: str
    slug: str
    name: str

    @property
    def label(self) -> str:
        return f"{self.name} ({self.provider}:{self.slug})"


def dead_for_three_scans(conn: Connection, run_id: int) -> list[DeadBoard]:
    """This run and the board's previous two PIPELINE board scans must all have failed dead.

    Filter before ranking: lanes, standalone scans and filtered CLI scans neither count nor
    reset a streak. Old rows lack typed evidence and deliberately cannot qualify.
    """
    history = select(
        board_scans.c.company_id, board_scans.c.run_id, board_scans.c.dead,
        board_scans.c.status,
        func.row_number().over(
            partition_by=board_scans.c.company_id,
            order_by=board_scans.c.run_id.desc(),
        ).label("position"),
    ).where(
        board_scans.c.scan_kind == "board", board_scans.c.pipeline_scan.is_(True),
        board_scans.c.run_id <= run_id,
    ).subquery()
    chronic = select(history.c.company_id).where(history.c.position <= 3).group_by(
        history.c.company_id
    ).having(
        func.count() == 3, func.min(history.c.dead) == 1,
        func.min(history.c.status == "failed") == 1, func.max(history.c.run_id) == run_id,
    )
    rows = conn.execute(select(
        companies.c.id, companies.c.provider, companies.c.slug, companies.c.name,
    ).where(companies.c.id.in_(chronic)).order_by(companies.c.provider, companies.c.slug))
    return [DeadBoard(r.id, r.provider, r.slug, r.name) for r in rows]


def dead_boards_alert(boards: list[DeadBoard]) -> str:
    names = ", ".join(b.label for b in boards[:10])
    rest = f"; {len(boards) - 10} more" if len(boards) > 10 else ""
    return f"{len(boards)} boards dead for 3+ scans: {names}{rest}; full list in the funnel"


#: A board on the silent list has done nothing but fail for this many days (T502).
SILENT_DAYS = 3


@dataclass(frozen=True)
class SilentBoard:
    company_id: int
    provider: str
    slug: str
    name: str
    #: The day of its last scan that did not fail, or None when it never had one.
    last_worked: date | None
    #: The day of the first failure after that.
    failing_since: date
    error: str

    @property
    def label(self) -> str:
        worked = (
            f"never worked, first tried {self.failing_since}" if self.last_worked is None
            else f"last worked {self.last_worked}"
        )
        return f"{self.name} ({self.provider}:{self.slug}), {worked}"


def silent_boards(conn: Connection, run_id: int, now: datetime) -> list[SilentBoard]:
    """Boards that failed in this run, and in every scan since a day `SILENT_DAYS` or more ago.

    Counted from the first failure, not from the last good scan: after a week with the machine off,
    one bad night is still one bad night. A lane's read says nothing about the board, so it neither
    counts as a failure nor ends one. The board that went silent last comes first, because it is the
    one nobody has looked at yet.
    """
    failed = board_scans.alias()
    is_failure = (failed.c.status == "failed", failed.c.scan_kind == "board")
    tonight = select(failed.c.company_id, failed.c.error).where(
        *is_failure, failed.c.run_id == run_id
    )
    this_run = {r.company_id: r.error or "" for r in conn.execute(tonight)}
    worked = select(
        board_scans.c.company_id, func.max(board_scans.c.finished_at).label("at"),
    ).where(
        # Named, not `!= 'failed'`: the index on status is what keeps this off the whole table.
        board_scans.c.status.in_(["complete", "partial", "unchanged", "head"]),
        board_scans.c.scan_kind == "board", board_scans.c.company_id.in_(this_run),
    ).group_by(board_scans.c.company_id).subquery()
    rows = conn.execute(select(
        companies.c.id, companies.c.provider, companies.c.slug, companies.c.name,
        worked.c.at.label("worked"), func.min(failed.c.finished_at).label("since"),
    ).select_from(
        failed.join(companies, companies.c.id == failed.c.company_id)
        .outerjoin(worked, worked.c.company_id == failed.c.company_id)
    ).where(
        *is_failure, failed.c.company_id.in_(this_run),
        or_(worked.c.at.is_(None), failed.c.finished_at > worked.c.at),
    ).group_by(companies.c.id).order_by(
        func.min(failed.c.finished_at).desc(), companies.c.provider, companies.c.slug,
    ))
    return [
        SilentBoard(
            r.id, r.provider, r.slug, r.name, r.worked.date() if r.worked else None,
            r.since.date(), this_run[r.id],
        )
        for r in rows if (now.date() - r.since.date()).days >= SILENT_DAYS
    ]


def silent_boards_alert(boards: list[SilentBoard]) -> str:
    names = "; ".join(b.label for b in boards[:10])
    rest = f"; {len(boards) - 10} more" if len(boards) > 10 else ""
    return (
        f"{len(boards)} boards failed every scan for {SILENT_DAYS}+ days: {names}{rest}; "
        "full list in the funnel"
    )


def _unwatch_id(conn: Connection, company_id: int) -> None:
    """The evidenced row itself: `unwatch` resolves a slug and can land on a healthy alias, and
    records a person's removal, which this is not."""
    conn.execute(update(companies).where(companies.c.id == company_id).values(watched=False))


# The newest links read for a rename. All of them must name one other board.
_RENAME_LINKS = 5


def _renamed_to(conn: Connection, board: DeadBoard) -> str | None:
    """The slug this board's own newest job links name on the SAME provider, if it is another one.

    An ATS keeps answering a renamed board's old key for a while and its listing already links each
    job under the new one (T444), so the last listings read say where the board went. Links
    to an employer's own site, or to an ATS page that is no board (`/embed/`), leave the question
    open. Only providers whose slug is a bare handle: a Workday link drops the slice a slug carries.
    """
    if board.provider not in MIGRATION_TARGETS:
        return None
    urls = conn.execute(
        select(postings.c.url).where(postings.c.company_id == board.company_id)
        .order_by(postings.c.last_seen_at.desc(), postings.c.id.desc()).limit(_RENAME_LINKS)
    ).scalars().all()
    named: dict[str, str] = {}
    for url in urls:
        try:
            provider, slug = parse_board_target(url or "")
        except UnknownBoardURL:
            return None
        if provider != board.provider or slug.casefold() in ATS_CHROME:
            return None
        named.setdefault(unquote(slug).casefold(), slug)
    if len(named) != 1 or unquote(board.slug).casefold() in named:
        return None
    return next(iter(named.values()))


def follow_board_moves(
    engine: Engine, settings: Settings, boards: list[DeadBoard],
) -> tuple[list[str], list[str]]:
    """At most four candidate health checks per dead board; no change on a probe error.

    A rename on the same provider is read first, from the board's own job links (`_renamed_to`):
    the one move the same-handle candidates can never find.

    Each watch replacement commits together. Unwatch never closes or deletes postings: the
    existing death sweep owns those once their company is unwatched.
    """
    providers = build_providers()
    fetcher = _ProbeFetcher(settings)
    actions: list[str] = []
    errors: list[str] = []
    refused: set[str] = set()

    def probe(targets: list[tuple[str, str]]) -> dict[tuple[str, str], BoardHealth]:
        """One board's candidates, in target order, up to the first OK (T381).

        `suggest_migrations` takes the first OK in that order, so a later candidate cannot
        change the choice and its error must not veto it. A provider that ended a request with
        429 earlier in this call is not asked again: Workable answers 429 to a client that asks
        for a few absent accounts, and every later ask would be retried into the same throttle.
        Nothing else refuses a provider: a malformed body, a 500 or a corrupt response (which
        reads as UNREACHABLE) can be one board's own answer.
        """
        results = {}
        for provider, slug in targets:
            if provider in refused:
                raise BoardMoveProbeError(
                    f"{provider}:{slug} not asked: {provider} throttled earlier"
                )
            fetcher.last_failure = None
            health = providers[provider].healthcheck(fetcher, slug)
            if health in (BoardHealth.ERROR, BoardHealth.UNREACHABLE):
                failure = fetcher.last_failure
                if failure is not None and failure.status_code == 429:
                    refused.add(provider)
                raise BoardMoveProbeError(f"{provider}:{slug} returned {health.value}")
            results[(provider, slug)] = health
            if health is BoardHealth.OK:
                break
        return results

    dead_ids = {board.company_id for board in boards}
    for board in boards:
        try:
            with engine.connect() as conn:
                watched = get_watched_companies(conn)
                renamed = _renamed_to(conn, board)
            if not any(r.id == board.company_id for r in watched):
                continue
            covered = next((r for r in watched if renamed is not None and
                            r.provider == board.provider and r.id not in dead_ids and
                            unquote(r.slug).casefold() == unquote(renamed).casefold()), None)
            # Before the same-handle reading below: a namesake on another provider must not hide it.
            by_link = (covered is None and renamed is not None and
                       probe([(board.provider, renamed)])[board.provider, renamed]
                       is BoardHealth.OK)
            if covered is None and not by_link:
                covered = next((r for r in watched if r.provider != board.provider and
                                r.id not in dead_ids and
                                r.name.casefold() == board.name.casefold() and
                                company_key(r.provider, r.slug).casefold() ==
                                company_key(board.provider, board.slug).casefold()), None)
            undo = join(["boardwatch", "--data-dir", str(settings.data_dir),
                         "companies", "add", f"{board.provider}:{board.slug}"])
            if covered is not None:
                with engine.begin() as conn:
                    _unwatch_id(conn, board.company_id)
                actions.append(
                    f"Unwatched {board.provider}:{board.slug}; already watched on "
                    f"{covered.provider}:{covered.slug}. Undo: `{undo}`"
                )
                continue
            if by_link and renamed is not None:
                new_provider, new_slug = board.provider, renamed
            else:
                suggestions = suggest_migrations([(board.provider, board.slug)], probe)
                if not suggestions:
                    continue
                new_provider, new_slug = suggestions[0].new_provider, suggestions[0].new_slug
            with engine.begin() as conn:
                # A stored board under another name is another employer's: never rename it. The
                # board's own links name the target of a rename, so there the name may differ.
                # A board a person removed is never the target: that would undo the removal (T524).
                held = conn.execute(select(companies.c.name, companies.c.removed_at).where(
                    companies.c.provider == new_provider,
                    func.lower(companies.c.slug) == func.lower(new_slug),
                )).first()
                if held is not None and (held.removed_at is not None or (
                        not by_link and held.name.casefold() != board.name.casefold())):
                    continue
                slug = upsert_watch(conn, provider=new_provider, slug=new_slug,
                                    name=board.name, source="user")
                _unwatch_id(conn, board.company_id)
            undo += " && " + join(["boardwatch", "--data-dir", str(settings.data_dir),
                                   "companies", "remove", f"{new_provider}:{slug}"])
            actions.append(
                f"Moved {board.provider}:{board.slug} to {new_provider}:{slug}. "
                f"Undo: `{undo}`"
            )
        except Exception as exc:  # a failed probe or transaction changes no watch
            errors.append(f"board moves: {board.provider}:{board.slug}: {exc}")
    return actions, errors


class _ProbeFetcher(Fetcher):
    """The move probe's Fetcher: keeps the last failed GET, because a health check reports a
    throttled host and one board's bad answer alike as ERROR (T381)."""

    last_failure: FetchFailure | None = None

    def get(
        self,
        url: str,
        validators: ResponseValidators | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        min_host_delay: float | None = None,
    ) -> FetchResult:
        try:
            return super().get(url, validators, headers=headers, min_host_delay=min_host_delay)
        except FetchFailure as exc:
            self.last_failure = exc
            raise


class BoardMoveProbeError(Exception):
    """A candidate could not be checked; leave this board's watches alone."""
