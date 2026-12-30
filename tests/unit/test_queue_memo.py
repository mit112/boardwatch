"""`GET /api/queue` answers from a kept copy (T429), and the page must never be able to tell.

So nearly every test here changes ONE thing the answer is built from and asserts that the very next
request shows it. The build counts are what prove the copy is used at all.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Engine

from boardwatch.delivery import queue_memo
from boardwatch.delivery import server as server_mod
from boardwatch.delivery.api import ApiContext, detail_payload, queue_payload
from boardwatch.delivery.queue_memo import QueueAnswer, QueueMemo, keep_queue_warm
from boardwatch.rank.application_limit import EMPLOYER_GROUPS_FILENAME
from boardwatch.store import delivery_queries
from boardwatch.store.db import DB_FILENAME
from boardwatch.store.queue_state import mark_job_manual
from tests.unit.test_web_server import (  # noqa: F401 - `_scratch_dirs`, `engine`, `ctx`, `live` are fixtures
    JD_ELIGIBLE,
    NOW,
    Live,
    _deliver,
    _scratch_dirs,
    call,
    ctx,
    engine,
    live,
)


@pytest.fixture(autouse=True)
def _stamp_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed clock hour, so a suite that runs across one does not rebuild for that; and no
    settling time (below zero, since a file's clock can run a tick ahead of Python's), so every
    answer is kept and only the stamp can notice a change."""
    _set_hour(monkeypatch, 9)
    monkeypatch.setattr(queue_memo, "SETTLE_S", -60.0)


def _set_hour(monkeypatch: pytest.MonkeyPatch, hour: int) -> None:
    class At(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 12, 16, hour, 30)

    monkeypatch.setattr(queue_memo, "datetime", At)


@pytest.fixture()
def builds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """One entry per real build behind the served route."""
    counted: list[int] = []
    real = server_mod.queue_and_limits

    def counting(*args: Any) -> tuple[dict[str, Any], frozenset[int]]:
        counted.append(1)
        return real(*args)

    monkeypatch.setattr(server_mod, "queue_and_limits", counting)
    return counted


def _memo(ctx: ApiContext, build: Callable[[], bytes]) -> QueueMemo:  # noqa: F811
    return QueueMemo(ctx, lambda: QueueAnswer(build(), frozenset()))


def _queue(live: Live) -> dict[str, Any]:  # noqa: F811
    response = call(live, "/api/queue", bearer=live.token)
    assert response.status == 200
    return response.json()


def _listed(live: Live) -> set[int]:  # noqa: F811
    answer = _queue(live)
    return {row["posting_id"] for key in ("rows", "review", "manual") for row in answer[key]}


def test_an_unchanged_store_is_built_once(
    live: Live, engine: Engine, builds: list[int]  # noqa: F811
) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "a")
    first = call(live, "/api/queue", bearer=live.token)
    again = [call(live, "/api/queue", bearer=live.token) for _ in range(3)]
    assert posting_id in {row["posting_id"] for row in first.json()["rows"]}
    assert [r.body for r in again] == [first.body] * 3
    assert len(builds) == 1


def test_the_kept_answer_still_needs_the_token(live: Live, engine: Engine) -> None:  # noqa: F811
    _queue(live)
    assert call(live, "/api/queue").status == 401


def test_a_skip_made_in_the_page_is_gone_from_the_next_answer(
    live: Live, engine: Engine  # noqa: F811
) -> None:
    with engine.begin() as conn:
        gone, _ = _deliver(conn, "a")
        stays, _ = _deliver(conn, "b")
    assert _listed(live) == {gone, stays}
    assert call(live, f"/api/queue/{gone}/skipped", method="POST", bearer=live.token).status == 200
    assert _listed(live) == {stays}


def test_each_commit_by_another_writer_is_in_the_next_answer(
    live: Live, engine: Engine, tmp_path: Path  # noqa: F811
) -> None:
    """A run holds the store open and commits for hours, so its commits sit in the write-ahead log:
    appended to it, and after a checkpoint written over its start without it growing."""
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "a", title="Software Engineer 0")
    writer = sqlite3.connect(tmp_path / "data" / DB_FILENAME, isolation_level=None)
    try:
        for n in range(1, 8):
            title = f"Software Engineer {n}"
            writer.execute("UPDATE postings SET title = ? WHERE id = ?", (title, posting_id))
            (row,) = [r for r in _queue(live)["rows"] if r["posting_id"] == posting_id]
            assert row["title"] == title
            if n % 3 == 0:
                writer.execute("PRAGMA wal_checkpoint(FULL)").fetchall()
    finally:
        writer.close()


def test_a_command_that_wrote_and_exited_is_in_the_next_answer(
    live: Live, engine: Engine, builds: list[int], tmp_path: Path  # noqa: F811
) -> None:
    """The last writer to close folds the write-ahead log into the store and removes it, so only
    the store file shows that anything happened. Reading must not look like a change either: the
    reader leaves an EMPTY log behind."""
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "a", title="Software Engineer")
    engine.dispose()
    db = tmp_path / "data" / DB_FILENAME
    wal = db.with_name(f"{DB_FILENAME}-wal")
    assert not wal.exists()
    _queue(live)
    _queue(live)
    assert len(builds) == 1
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("UPDATE postings SET title = 'Backend Engineer' WHERE id = ?", (posting_id,))
    writer.close()
    assert not wal.exists() or wal.stat().st_size == 0
    (row,) = [r for r in _queue(live)["rows"] if r["posting_id"] == posting_id]
    assert row["title"] == "Backend Engineer"


def test_a_config_file_added_edited_or_removed_rebuilds(
    live: Live, ctx: ApiContext, builds: list[int]  # noqa: F811
) -> None:
    path = ctx.settings.config_dir / "sponsor-exclusions.txt"
    _queue(live)
    for act in (
        lambda: path.write_text("one\n", encoding="utf-8"),
        lambda: path.write_text("two\n", encoding="utf-8"),  # the same size
        path.unlink,
    ):
        before = len(builds)
        act()
        _queue(live)
        assert len(builds) == before + 1


def test_a_link_ledger_outside_the_config_directory_rebuilds(
    live: Live, ctx: ApiContext, engine: Engine, tmp_path: Path  # noqa: F811
) -> None:
    ledger = tmp_path / "elsewhere" / "links.json"
    ledger.parent.mkdir()
    ledger.write_text("{}", encoding="utf-8")
    (ctx.settings.config_dir / "apply-routes.toml").write_text(
        f"link_ledgers = [{json.dumps(str(ledger))}]\n"
        'auto_hosts = ["ashbyhq.com"]\nunresolved_hosts = ["linkedin.com"]\nno_employer_statuses = ["none"]\n',
        encoding="utf-8",
    )
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "a", url="https://www.linkedin.com/jobs/view/1")
    before = _queue(live)
    assert before["apply_routes"]["problem"] is None
    ledger.write_text(json.dumps({str(posting_id): {"company_status": "none"}}), encoding="utf-8")
    after = _queue(live)
    assert before != after  # the finished check changes how the job says to apply


def test_a_new_clock_hour_rebuilds(
    live: Live, builds: list[int], monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _queue(live)
    _set_hour(monkeypatch, 10)
    _queue(live)
    assert len(builds) == 2


def test_a_commit_during_the_build_is_in_the_next_answer(
    ctx: ApiContext, engine: Engine  # noqa: F811
) -> None:
    """The build reads, then the store moves, then the build ends: what it read is already old."""
    marker = ctx.settings.config_dir / "moved.txt"
    answers = iter([b"before", b"after"])

    def build() -> bytes:
        answer = next(answers)
        if answer == b"before":
            marker.write_text("x", encoding="utf-8")
        return answer

    memo = _memo(ctx, build)
    assert memo.body() == b"before"
    assert memo.body() == b"after"


def test_an_answer_built_just_after_a_write_is_not_kept(
    ctx: ApiContext, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """SQLite writes a commit to the log, and only then lets readers see it. A build in between
    reads the old rows, and publishing the commit touches no file this can look at."""
    monkeypatch.setattr(queue_memo, "SETTLE_S", 5.0)
    monkeypatch.setattr(queue_memo, "_BUNDLED", ())  # a fresh checkout has just written them
    db = tmp_path / "data" / DB_FILENAME
    written = [p for p in (db, db.with_name(f"{DB_FILENAME}-wal")) if p.exists()]
    answers = iter([b"before the commit was visible", b"after", b"not needed"])
    memo = _memo(ctx, lambda: next(answers))
    for path in (*ctx.settings.config_dir.iterdir(), *written):
        os.utime(path, (time.time() - 60, time.time() - 60))
    os.utime(written[-1], (time.time() - 1, time.time() - 1))
    assert memo.body() == b"before the commit was visible"
    assert memo.body() == b"after"
    os.utime(written[-1], (time.time() - 60, time.time() - 60))
    assert memo.body() == b"not needed"  # still for long enough: this one is kept
    assert memo.body() == b"not needed"


def test_a_pane_opened_right_after_a_click_builds_no_list_of_its_own(
    ctx: ApiContext, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Within the settling time the list is built for each request (above). The pane takes the
    answer the list was just served from, and stops trusting it once the store is still."""
    limits = iter([frozenset({1}), frozenset({2}), frozenset({3}), frozenset({4})])
    memo = QueueMemo(ctx, lambda: QueueAnswer(b"list", next(limits)))
    (ctx.settings.config_dir / "written.txt").write_text("just now", encoding="utf-8")
    monkeypatch.setattr(queue_memo, "SETTLE_S", 600.0)
    memo.body()
    assert memo.past_limit() == {1}
    memo.body()  # the list itself is built again
    assert memo.past_limit() == {2}
    monkeypatch.setattr(queue_memo, "SETTLE_S", -60.0)  # nothing was written, and time has passed
    assert memo.past_limit() == {3}
    assert memo.past_limit() == {3}


def test_packaged_data_that_moves_rebuilds(
    live: Live, builds: list[int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    packaged = tmp_path / "taxonomy.yaml"
    packaged.write_text("a", encoding="utf-8")
    assert {path.name for path in queue_memo._BUNDLED if path.is_file()} == {
        "taxonomy.yaml", "leveling.yaml", "rules.yaml", "work_kinds.yaml",
    }
    monkeypatch.setattr(queue_memo, "_BUNDLED", (packaged,))
    _queue(live)
    packaged.write_text("b", encoding="utf-8")
    _queue(live)
    assert len(builds) == 2


def test_a_failed_build_is_reported_and_tried_again(ctx: ApiContext) -> None:  # noqa: F811
    outcomes: Iterator[bytes | Exception] = iter([OSError("no store"), b"built"])

    def build() -> bytes:
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    memo = _memo(ctx, build)
    with pytest.raises(OSError, match="no store"):
        memo.body()
    assert memo.body() == b"built"


def test_requests_that_arrive_together_share_one_build(ctx: ApiContext) -> None:  # noqa: F811
    building, second_build = threading.Event(), threading.Event()
    built: list[int] = []

    def build() -> bytes:
        built.append(1)
        if len(built) > 1:
            second_build.set()
        building.set()
        # Long enough for the others to arrive; cut short the moment one of them builds too.
        second_build.wait(timeout=0.5)
        return b"x"

    memo = _memo(ctx, build)
    got: list[bytes] = []
    threads = [threading.Thread(target=lambda: got.append(memo.body())) for _ in range(4)]
    threads[0].start()
    assert building.wait(timeout=10)
    for thread in threads[1:]:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert got == [b"x"] * 4
    assert len(built) == 1


class _Stop(Exception):
    pass


def test_the_warmer_builds_at_once_and_then_only_when_a_change_has_settled(
    ctx: ApiContext,  # noqa: F811
) -> None:
    built: list[int] = []
    memo = _memo(ctx, lambda: bytes(built.append(1) or b"x"))
    changing = ctx.settings.config_dir / "run-output.txt"
    seen: list[int] = []

    def sleep(_seconds: float) -> None:
        # Looks 1-2 find nothing new; 3-5 each find another change; 6 and 7 find it settled.
        seen.append(len(built))
        if len(seen) in (2, 3, 4):
            changing.write_text("x" * len(seen), encoding="utf-8")
        if len(seen) == 7:
            raise _Stop

    with pytest.raises(_Stop):
        keep_queue_warm(memo, sleep=sleep)
    assert seen == [1, 1, 1, 1, 1, 2, 2]


@pytest.mark.parametrize("fails", [False, True])
def test_the_work_that_waits_for_the_first_build_starts_once_after_it(
    ctx: ApiContext,  # noqa: F811
    fails: bool,
) -> None:
    order: list[str] = []

    def build() -> bytes:
        order.append("build")
        if fails:
            raise OSError("the store is not mounted yet")
        return b"x"

    def sleep(_seconds: float) -> None:
        order.append("look")
        if order.count("look") == 3:
            raise _Stop

    with pytest.raises(_Stop):
        keep_queue_warm(
            _memo(ctx, build), sleep=sleep, first_built=lambda: order.append("waiting work")
        )
    assert order[:3] == ["build", "waiting work", "look"]
    assert order.count("waiting work") == 1


def test_the_warmer_outlives_a_failure(ctx: ApiContext) -> None:  # noqa: F811
    outcomes = iter([None, b"built"])

    def build() -> bytes:
        outcome = next(outcomes)
        if outcome is None:
            raise OSError("the store is not mounted yet")
        return outcome

    memo = _memo(ctx, build)
    looks: list[int] = []

    def sleep(_seconds: float) -> None:
        looks.append(1)
        if len(looks) == 2:
            raise _Stop

    with pytest.raises(_Stop):
        keep_queue_warm(memo, sleep=sleep)
    assert memo.body() == b"built"
    assert next(outcomes, None) is None  # built by the warmer, not by the call above


# ------------------------------------------------- T576: the pane takes the limit from the list

ONE_ONLY = f"{JD_ELIGIBLE}\nPlease note we accept only one application per candidate."
HELD = "application_limit_reached"


def _one_employer(ctx: ApiContext, *keys: str) -> None:  # noqa: F811
    """`_deliver` gives every lead a company of its own; this makes them one employer."""
    names = ", ".join(f"Acme {key}" for key in keys)
    path = ctx.settings.config_dir / EMPLOYER_GROUPS_FILENAME
    path.write_text(f"acme: [{names}]\n", encoding="utf-8")


def _reasons(answer: dict[str, Any]) -> dict[int, str | None]:
    return {r["posting_id"]: r["review_reason"] for r in answer["rows"] + answer["review"]}


def _pane(live: Live, posting_id: int) -> str | None:  # noqa: F811
    response = call(live, f"/api/queue/{posting_id}", bearer=live.token)
    assert response.status == 200
    reason: str | None = response.json()["row"]["review_reason"]
    return reason


def test_the_pane_takes_the_limit_from_the_list_it_was_served_with(
    live: Live, engine: Engine, ctx: ApiContext, builds: list[int],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_employer(ctx, "a", "b")
    with engine.begin() as conn:
        a, _ = _deliver(conn, "a", body=ONE_ONLY)
        b, _ = _deliver(conn, "b", body=ONE_ONLY)
    listed = _reasons(_queue(live))
    assert set(listed) == {a, b}
    assert sorted(listed.values(), key=str) == [None, HELD]
    reads: list[int] = []
    real = delivery_queries.past_application_limit

    def counted(conn: Connection) -> set[int]:
        reads.append(1)
        return real(conn)

    monkeypatch.setattr(delivery_queries, "past_application_limit", counted)
    assert {a: _pane(live, a), b: _pane(live, b)} == listed
    assert (len(builds), reads) == (1, [])


def test_an_application_holds_the_other_lead_in_the_pane_at_once(
    live: Live, engine: Engine, ctx: ApiContext  # noqa: F811
) -> None:
    """The list is not asked again: the kept answer must notice the application by itself."""
    _one_employer(ctx, "hand", "b")
    with engine.begin() as conn:
        hand, hand_job = _deliver(conn, "hand", body=ONE_ONLY)
        b, _ = _deliver(conn, "b", body=ONE_ONLY)
        mark_job_manual(conn, job_id=hand_job, at=NOW)
    assert _reasons(_queue(live)) == {b: None}
    assert _pane(live, b) is None
    assert call(live, f"/api/queue/{hand}/applied", method="POST", bearer=live.token).status == 200
    assert _pane(live, b) == HELD


def test_a_pane_asked_for_without_the_kept_answer_holds_the_same_lead(
    engine: Engine, ctx: ApiContext  # noqa: F811
) -> None:
    """The CLI and MCP path."""
    _one_employer(ctx, "a", "b")
    with engine.begin() as conn:
        a, _ = _deliver(conn, "a", body=ONE_ONLY)
        b, _ = _deliver(conn, "b", body=ONE_ONLY)
    with engine.connect() as conn:
        listed = _reasons(queue_payload(conn, ctx))
        panes = {p: detail_payload(conn, ctx, p) for p in (a, b)}
    assert sorted(listed.values(), key=str) == [None, HELD]
    assert {p: pane["row"]["review_reason"] for p, pane in panes.items() if pane} == listed
