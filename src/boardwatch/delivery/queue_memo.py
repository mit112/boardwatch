"""The built `GET /api/queue` answer, kept until something it was built from changes (T429).

Building it costs about 2.3 s of CPU on a list of 3,600 jobs, and up to 20 s after a nightly run has
pushed the store out of the OS cache. An open tab asks for it every 30 s and the answer is nearly
always the one it already had. So the bytes are kept beside a stamp of every file they were built
from, and `keep_queue_warm` rebuilds them before anyone asks.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import NamedTuple

from boardwatch.delivery.api import ApiContext
from boardwatch.delivery.apply_routes import load_apply_routes
from boardwatch.store.db import DB_FILENAME

#: How often the warmer looks, and so how long the store must sit still before it rebuilds. A run
#: commits far more often than this, so the warmer stays out of its way until it has finished.
WARM_INTERVAL_S = 30.0

#: An answer built this soon after an input was written is served and not kept. SQLite writes a
#: commit's bytes to the log a moment BEFORE readers can see it, so a build inside that moment
#: reads the old rows under a stamp the commit will not move again. Far longer than the moment.
SETTLE_S = 5.0

#: The packaged data the answer is computed from, which a pull moves under an editable install.
_BUNDLED = tuple(
    Path(str(files("boardwatch"))) / name
    for name in (
        "extract/taxonomy.yaml", "rank/leveling.yaml", "rank/work_kinds.yaml",
        "eligibility/rules.yaml",
    )
)

FileStamp = tuple[int, int, int]
Stamp = tuple[object, ...]


def _file_stamp(path: Path) -> FileStamp | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def queue_stamp(ctx: ApiContext) -> tuple[Stamp, bool]:
    """What the queue answer is built from, as a value that differs whenever one of them does, and
    whether all of it has been still for `SETTLE_S`.

    - The store and its write-ahead log. Every commit, by any process, writes one of the two.
    - Every file at the top of the config directory, and the link ledgers `apply-routes.toml` names,
      which live outside it, and the packaged data files.
    - The local clock hour. Scores, "posted N days ago" and the follow-ups due today move with the
      clock and not with a file, so no answer outlives its hour. The same limit covers the résumé
      PDFs, which are checked for existence: stamping thousands of them would cost what this saves.
    """
    db = (ctx.settings.data_dir / DB_FILENAME).resolve()
    wal = _file_stamp(db.with_name(f"{DB_FILENAME}-wal"))
    if wal is not None and wal[1] == 0:
        wal = None  # an empty log holds no commit; a reader creates one just by opening the store
    try:
        with os.scandir(ctx.settings.config_dir) as entries:
            config = sorted(Path(entry.path) for entry in entries if entry.is_file())
    except OSError:
        config = []
    routes = load_apply_routes(ctx.settings.config_dir).config
    ledgers = () if routes is None else routes.link_ledgers
    stamps = [_file_stamp(db), wal, *map(_file_stamp, (*config, *ledgers, *_BUNDLED))]
    newest_ns = max((stamp[2] for stamp in stamps if stamp is not None), default=0)
    return (
        (datetime.now().strftime("%Y-%m-%dT%H"), *config, *ledgers, *stamps),
        newest_ns <= time.time_ns() - SETTLE_S * 1e9,
    )


class QueueAnswer(NamedTuple):
    """`queue_and_limits` as it is kept: the served list, and the jobs past an employer's limit."""

    body: bytes
    past_limit: frozenset[int]


class QueueMemo:
    """One built answer. The lock is held while building, so a request that arrives during a build
    waits for that one instead of starting a second."""

    def __init__(self, ctx: ApiContext, build: Callable[[], QueueAnswer]) -> None:
        self._ctx = ctx
        self._build = build
        self._lock = threading.Lock()
        # The third part: whether its inputs had been still for `SETTLE_S` when it was built.
        self._built: tuple[Stamp, QueueAnswer, bool] | None = None

    def stamp(self) -> tuple[Stamp, bool]:
        return queue_stamp(self._ctx)

    def body(self) -> bytes:
        return self._answer().body

    def past_limit(self) -> frozenset[int]:
        """For the detail pane: the very answer the list beside it was served from.

        Also one too fresh to serve as a list again, as long as it is still that fresh. The next
        job opens right after a click, and building the whole list for it, beside the list the
        click asked for, took longer than reading the limits did."""
        return self._answer(as_served=True).past_limit

    def _answer(self, *, as_served: bool = False) -> QueueAnswer:
        with self._lock:
            # Taken BEFORE the build reads the store: a commit that lands between the two leaves a
            # newer answer under an older stamp, which the next request rebuilds. The other order
            # would keep an older answer under the newer stamp.
            stamp, settled = self.stamp()
            if self._built is not None:
                built_at, answer, was_settled = self._built
                if built_at == stamp and (was_settled or (as_served and not settled)):
                    return answer
            answer = self._build()
            self._built = (stamp, answer, settled)
            return answer


def keep_queue_warm(
    memo: QueueMemo,
    *,
    sleep: Callable[[float], object] = time.sleep,
    first_built: Callable[[], object] = lambda: None,
) -> None:
    """Build the answer now, then again each time its inputs have changed and gone quiet.

    Runs for the life of the viewer, on a daemon thread. A failure is dropped: the request that
    meets the same one answers it by name, and this only ever saves that request time.

    `first_built` is called once, after the first build, whether it worked or not: the start-up work
    that would slow that build waits for it.
    """
    seen: Stamp | None = None
    first = True
    while True:
        try:
            stamp, _settled = memo.stamp()
            if seen is None or stamp == seen:
                memo.body()
            seen = stamp
        except Exception:  # noqa: BLE001 - see the docstring
            pass
        if first:
            first = False
            first_built()
        sleep(WARM_INTERVAL_S)
