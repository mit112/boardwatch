"""T560: a board with a refused request is asked once more, after its group's first tries.

The first answer is held, not applied; exactly one of the two is applied. A group (Workday's data
centre) takes one second try at a time, only while none of its boards is queued or in flight, and
`RETRY_TAIL_SECONDS` after the last first try no new one starts.
"""

from __future__ import annotations

import io
import threading
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from rich.console import Console
from sqlalchemy import Engine, func, insert, select

from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers.base import BoardHealth
from boardwatch.providers.workday import WorkdayProvider
from boardwatch.reports.run_funnel import funnel_to_dict, funnel_to_markdown
from boardwatch.scan import coordinator
from boardwatch.scan.coordinator import ScanSummary, run_scan
from boardwatch.scan.workers import board_deadline_snapshot, fetch_board_job
from boardwatch.store import tables
from tests.unit.test_run_funnel_section_timings import _scanning_funnel


def _snapshot(
    request: BoardRequest, status: str = "complete", *, listed: int = 0, refused: int = 0,
    error: str | None = None, retries: int = 0, pending_gets: int = 0, unread: int = 0,
    capped: bool = False,
) -> BoardSnapshot:
    return BoardSnapshot(
        status=status,
        postings=[
            RawPosting(
                provider_posting_id=f"{request.slug}-{i}", title="Engineer",
                url=f"https://example.test/{request.slug}/{i}", locations=["Remote"],
                body_text="Python.", raw_json={},
            )
            for i in range(listed)
        ],
        url=request.url, observed_validators=None,
        error=error if error is not None or status == "complete" else "HTTP 429",
        throttle_exhausted=refused, throttle_retries=retries, pending_retry_gets=pending_gets,
        capped=capped,
        listed_ids=frozenset(f"{request.slug}-{i}" for i in range(listed + unread)),
    )


class _Grouped:
    """Boards named `<group>-<name>`, each on its own host unless `hosts` says otherwise.

    `answers[slug]` is what its tries return, in order (the last one repeats); `delays[slug]` how
    long each try takes. `log` holds (slug, try number, start, end)."""

    name = "grouped"
    board_hosts: tuple[str, ...] = ()

    def __init__(
        self, answers: dict[str, Sequence[dict[str, Any]]] | None = None,
        delays: dict[str, Sequence[float]] | None = None, hosts: dict[str, str] | None = None,
    ) -> None:
        self.answers = answers or {}
        self.delays = delays or {}
        self.hosts = hosts or {}
        self.calls: Counter[str] = Counter()
        self.log: list[tuple[str, int, float, float]] = []
        self.lock = threading.Lock()
        self.on_try: Any = None

    def throttle_group(self, slug: str) -> str | None:
        return slug.split("-")[0]

    def board_url(self, slug: str) -> str:
        return f"https://{self.hosts.get(slug, slug)}.example/{slug}"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        slug = request.slug
        with self.lock:
            self.calls[slug] += 1
            turn = self.calls[slug]
        start = time.monotonic()
        if self.on_try is not None:
            self.on_try(fetcher, slug, turn)
        delays = self.delays.get(slug, (0.0,))
        time.sleep(delays[min(turn, len(delays)) - 1])
        answers = self.answers.get(slug, ({},))
        with self.lock:
            self.log.append((slug, turn, start, time.monotonic()))
        if turn > 2:  # a loop that asks again and again must fail its test, never hang it
            answers = ({},)
        return _snapshot(request, **answers[min(turn, len(answers)) - 1])

    def span(self, slug: str, turn: int) -> tuple[float, float]:
        return next((s, e) for name, n, s, e in self.log if name == slug and n == turn)

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        return BoardHealth.OK


REFUSED = {"status": "failed", "refused": 1}
OK: dict[str, Any] = {}


def _add(engine: Engine, *slugs: str) -> None:
    with engine.begin() as conn:
        for slug in slugs:
            conn.execute(
                insert(tables.companies).values(
                    name=slug, provider="grouped", slug=slug, source="user", watched=True
                )
            )


def _scan(
    engine: Engine, tmp_path: Path, provider: _Grouped, *, workers: int = 4,
    console: Console | None = None,
) -> ScanSummary:
    settings = Settings(
        data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, scan_workers=workers,
        board_deadline_seconds=900,
    )
    return run_scan(engine, settings, providers={"grouped": provider}, console=console)


def _rows(engine: Engine) -> list[tuple[str, str, int, str | None]]:
    with engine.connect() as conn:
        return [
            (str(r.slug), str(r.status), int(r.postings_listed), r.error)
            for r in conn.execute(
                select(
                    tables.companies.c.slug, tables.board_scans.c.status,
                    tables.board_scans.c.postings_listed, tables.board_scans.c.error,
                ).join(tables.companies).order_by(tables.companies.c.slug)
            )
        ]


def test_refused_then_complete_applies_the_second_once_and_counts_both_tries(
    engine: Engine, tmp_path: Path
) -> None:
    _add(engine, "a-one")
    provider = _Grouped({"a-one": (
        {"status": "failed", "refused": 2, "retries": 4, "pending_gets": 1},
        {"listed": 3, "retries": 1, "pending_gets": 2},
    )})
    out = io.StringIO()

    summary = _scan(engine, tmp_path, provider, console=Console(file=out, width=200))

    assert provider.calls["a-one"] == 2
    assert _rows(engine) == [("a-one", "complete", 3, None)]
    assert (summary.companies, summary.complete, summary.failed, summary.errors) == (1, 1, 0, [])
    assert (summary.throttle_retries, summary.pending_retry_gets) == (5, 3)
    assert summary.throttle_exhausted == []
    assert summary.fetch_cost["grouped"].boards == 1
    assert (summary.retried, summary.retried_better, summary.retry_not_asked) == (1, 1, 0)
    assert "asked 1 refused board(s) again, 1 came back better; 0 not asked again" in out.getvalue()


@pytest.mark.parametrize(
    ("first", "second", "applied", "better"),
    [
        (("partial", 3), ("failed", 0), "first", 0),
        (("partial", 3), ("partial", 1), "first", 0),
        (("partial", 1), ("partial", 3), "second", 1),
        (("partial", 2), ("partial", 2), "second", 0),
        (("failed", 0), ("partial", 1), "second", 1),
    ],
)
def test_the_second_answer_is_applied_unless_it_is_worse(
    engine: Engine, tmp_path: Path, first: tuple[str, int], second: tuple[str, int],
    applied: str, better: int,
) -> None:
    _add(engine, "a-one")
    provider = _Grouped({"a-one": tuple(
        {"status": status, "listed": listed, "refused": 1, "error": name}
        for name, (status, listed) in (("first", first), ("second", second))
    )})

    summary = _scan(engine, tmp_path, provider)

    status, listed = first if applied == "first" else second
    assert _rows(engine) == [("a-one", status, listed, applied)]
    assert provider.calls["a-one"] == 2
    assert summary.throttle_exhausted == ["a-one"]
    assert summary.retried_better == better


def test_ads_read_beat_ads_only_listed(engine: Engine, tmp_path: Path) -> None:
    """The first try read 3 of 5 jobs; the second listed 9 and read none, so the 3 are kept."""
    _add(engine, "a-one")
    provider = _Grouped({"a-one": (
        {"status": "partial", "listed": 3, "unread": 2, "refused": 1},
        {"status": "partial", "listed": 0, "unread": 9, "refused": 1},
    )})

    summary = _scan(engine, tmp_path, provider)

    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(tables.postings)).scalar_one() == 3
    assert (summary.new, summary.retried, summary.retried_better) == (3, 1, 0)


def test_a_second_try_the_deadline_cut_off_leaves_the_first_answer(
    engine: Engine, tmp_path: Path
) -> None:
    _add(engine, "a-one")
    provider = _Grouped({"a-one": (
        {"status": "failed", "refused": 1, "error": "first"},
        {"status": "failed", "capped": True, "error": "board deadline"},
    )})

    _scan(engine, tmp_path, provider)

    assert _rows(engine) == [("a-one", "failed", 0, "first")]


def test_a_board_is_never_asked_a_third_time(engine: Engine, tmp_path: Path) -> None:
    _add(engine, "a-one", "a-two", "b-one")
    provider = _Grouped({slug: (REFUSED,) for slug in ("a-one", "a-two", "b-one")})

    summary = _scan(engine, tmp_path, provider)

    assert provider.calls == {"a-one": 2, "a-two": 2, "b-one": 2}
    assert (summary.failed, summary.retried, len(_rows(engine))) == (3, 3, 3)


def test_first_tries_win_a_free_worker(engine: Engine, tmp_path: Path) -> None:
    _add(engine, "a-one", "b-one", "c-one")
    provider = _Grouped({"a-one": (REFUSED, OK)})

    _scan(engine, tmp_path, provider, workers=1)

    assert [(slug, turn) for slug, turn, *_ in provider.log] == [
        ("a-one", 1), ("b-one", 1), ("c-one", 1), ("a-one", 2),
    ]


def test_a_group_waits_for_its_first_tries_while_other_groups_run_on(
    engine: Engine, tmp_path: Path
) -> None:
    """`a-queued` shares a host with the slow `c-slow`, so it is queued and not in flight when
    `a-one` is refused, and still queued when `a-slow`, the last of group a in flight,
    ends. Group b has nothing left and is asked at once."""
    _add(engine, "c-slow", "a-queued", "a-one", "a-slow", "b-one")
    provider = _Grouped(
        {"a-one": (REFUSED, OK), "b-one": (REFUSED, OK)},
        delays={"c-slow": (0.3,), "a-queued": (0.3,), "a-slow": (0.1,)},
        hosts={"c-slow": "shared", "a-queued": "shared"},
    )

    _scan(engine, tmp_path, provider, workers=8)

    second_a = provider.span("a-one", 2)[0]
    assert second_a >= provider.span("a-slow", 1)[1]
    assert second_a >= provider.span("a-queued", 1)[1]
    assert provider.span("b-one", 2)[0] < provider.span("a-queued", 1)[1]


def test_one_second_try_a_group_at_a_time_and_two_groups_side_by_side(
    engine: Engine, tmp_path: Path
) -> None:
    slugs = ("a-one", "a-two", "b-one", "b-two")
    _add(engine, *slugs, "a-slow", "b-slow")  # both of a group are held when it drains
    provider = _Grouped(
        {slug: (REFUSED, OK) for slug in slugs},
        delays={**{slug: (0.0, 0.2) for slug in slugs}, "a-slow": (0.2,), "b-slow": (0.2,)},
    )

    _scan(engine, tmp_path, provider, workers=8)

    def overlap(x: str, y: str) -> bool:
        (s1, e1), (s2, e2) = provider.span(x, 2), provider.span(y, 2)
        return s1 < e2 and s2 < e1

    assert not overlap("a-one", "a-two")
    assert not overlap("b-one", "b-two")
    assert any(overlap(a, b) for a in ("a-one", "a-two") for b in ("b-one", "b-two"))


def test_the_board_with_the_fewest_requests_is_asked_first(engine: Engine, tmp_path: Path) -> None:
    requests = {"a-big": 30, "a-small": 2, "a-mid": 9}
    _add(engine, *requests)
    provider = _Grouped({slug: (REFUSED, OK) for slug in requests})

    def count(fetcher: Fetcher, slug: str, turn: int) -> None:
        fetcher._board.deadline.requests = requests[slug]  # what `_dispatch` would have counted

    provider.on_try = count

    _scan(engine, tmp_path, provider, workers=1)

    assert [slug for slug, turn, *_ in provider.log if turn == 2] == ["a-small", "a-mid", "a-big"]


def test_past_the_tail_the_held_answers_are_applied_and_counted(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The coordinator's clock is moved 200 s on during the first second try."""
    skew = [0.0]
    real = time.monotonic
    monkeypatch.setattr(
        coordinator, "time",
        SimpleNamespace(monotonic=lambda: real() + skew[0], sleep=time.sleep),
    )
    slugs = ("a-one", "a-three", "a-two")
    _add(engine, *slugs)
    provider = _Grouped({slug: (REFUSED, OK) for slug in slugs})

    def jump(fetcher: Fetcher, slug: str, turn: int) -> None:
        if turn == 2:
            skew[0] = 200.0

    provider.on_try = jump
    out = io.StringIO()

    summary = _scan(engine, tmp_path, provider, console=Console(file=out, width=200))

    assert sorted(provider.calls.values()) == [1, 1, 2]
    assert (summary.retried, summary.retry_not_asked) == (1, 2)
    assert (summary.complete, summary.failed, len(_rows(engine))) == (1, 2, 3)
    assert len(summary.throttle_exhausted) == 2
    assert "2 not asked again" in out.getvalue()


def test_an_outage_stays_an_outage_and_ends_inside_the_bound(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(coordinator, "RETRY_TAIL_SECONDS", 0.3, raising=False)
    slugs = [f"{group}-{i}" for group in "ab" for i in range(20)]
    _add(engine, *slugs)
    provider = _Grouped(
        {slug: (REFUSED,) for slug in slugs}, delays={slug: (0.0, 0.2) for slug in slugs}
    )

    started = time.monotonic()
    summary = _scan(engine, tmp_path, provider)
    took = time.monotonic() - started

    assert took < 2.0, f"{took:.1f}s; asking all 20 of a group again takes 4 s"
    assert summary.failed == 40
    assert summary.retry_not_asked == 40 - summary.retried > 0
    assert any("systemic scan outage" in error for error in summary.errors)
    with engine.connect() as conn:
        assert conn.execute(select(tables.runs.c.status)).scalar_one() == "failed"


def test_a_provider_without_the_hook_is_asked_once(engine: Engine, tmp_path: Path) -> None:
    class Plain(_Grouped):
        throttle_group = None  # type: ignore[assignment]

    _add(engine, "a-one")
    provider = Plain({"a-one": ({"status": "partial", "listed": 2, "refused": 1}, OK)})

    summary = _scan(engine, tmp_path, provider)

    assert provider.calls["a-one"] == 1
    assert _rows(engine) == [("a-one", "partial", 2, "HTTP 429")]
    assert summary.throttle_exhausted == ["a-one"]
    assert getattr(summary, "retried", 0) == 0


def test_a_board_failed_at_its_cap_is_not_asked_again(engine: Engine, tmp_path: Path) -> None:
    """The cap's verdict keeps the provider's counts, a refusal among them."""

    class Capped(_Grouped):
        def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
            refused = super().fetch_board(fetcher, request)
            return board_deadline_snapshot(request.url, 900, counts_from=refused)

    _add(engine, "a-one")
    provider = Capped({"a-one": (REFUSED,)})

    summary = _scan(engine, tmp_path, provider)

    assert provider.calls["a-one"] == 1
    assert summary.throttle_exhausted == ["a-one"]


def test_a_held_board_is_unsettled(engine: Engine, tmp_path: Path) -> None:
    """A kill between the tries: the board has no `board_scans` row, so a continued run, which
    settles from those rows, fetches it again. The other board is committed."""
    _add(engine, "a-one", "b-one")
    provider = _Grouped({"a-one": (REFUSED, OK)})
    seen: list[list[str]] = []

    def look(fetcher: Fetcher, slug: str, turn: int) -> None:
        if turn == 2:
            time.sleep(0.3)  # the refill runs before `b-one`'s apply; let that commit
            seen.append([row[0] for row in _rows(engine)])

    provider.on_try = look

    _scan(engine, tmp_path, provider, workers=1)

    assert seen == [["b-one"]]


def test_the_funnel_says_how_many_were_asked_again() -> None:
    funnel = _scanning_funnel()
    funnel = replace(funnel, scan=replace(
        funnel.scan, boards_retried=5, boards_retried_better=4, boards_retry_not_asked=2
    ))

    scan = funnel_to_dict(funnel)["scan"]
    assert isinstance(scan, dict)
    assert (
        scan["boards_retried"], scan["boards_retried_better"], scan["boards_retry_not_asked"]
    ) == (5, 4, 2)
    assert (
        "**5 refused board(s) were asked again**, 4 came back better; 2 were not asked again."
        in funnel_to_markdown(funnel)
    )


@pytest.mark.parametrize(
    ("slug", "group"),
    [
        ("acme.wd1.myworkdayjobs.com/acme/Careers", "wd1"),
        ("other.wd503.myworkdayjobs.com/other/External#jobFamily=Engineering", "wd503"),
        ("careers.example.com/acme/Careers", None),
        ("not-a-slug", None),
    ],
)
def test_workdays_group_is_its_data_centre(slug: str, group: str | None) -> None:
    assert WorkdayProvider.throttle_group(slug) == group


@pytest.mark.parametrize(
    ("headers", "exhausted", "retries"),
    [({}, 1, 1), ({"Retry-After": "3600"}, 0, 0)],
)
def test_a_workday_board_says_what_was_refused(
    tmp_path: Path, headers: dict[str, str], exhausted: int, retries: int
) -> None:
    """A request still 429 after its retries is refused. An over-cap `Retry-After` is not: the
    host said not to come back soon, so nothing asks again."""
    provider = WorkdayProvider()
    slug = "acme.wd1.myworkdayjobs.com/acme/Careers"
    settings = Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=2)
    request = BoardRequest(provider="workday", slug=slug, url=provider.board_url(slug))
    with respx.mock:
        respx.post(request.url).mock(return_value=httpx.Response(429, headers=headers))
        snapshot = fetch_board_job(
            provider, Fetcher(settings), request, time.monotonic() + 60, 60
        )

    assert snapshot.status == "failed"
    assert (snapshot.throttle_exhausted, snapshot.throttle_retries) == (exhausted, retries)
