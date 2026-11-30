"""The live run-status file the web viewer reads while a run is going (T287).

`<data_dir>/run-status.json`, rewritten whole at each stage boundary (`_StageClock.mark`) and at
each progress line (`StageProgress`), and once more when the run ends. A file, not a store row: the
viewer reads it without touching the store, and a write here can never contend for the store's
writer lock with the run itself.

A status write never fails the run (fail-open): a failed write is counted, said once on the
console, and the count rides in the next write that succeeds. A run killed before it could say it
ended leaves `state: running`; the viewer tells that apart by asking whether `pid` is alive.
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Any, cast

from rich.console import Console

from boardwatch.core.clock import utcnow
from boardwatch.pipeline.progress import ProgressUpdate, progress_sink

SCHEMA = "boardwatch.run-status/1"
FILE_NAME = "run-status.json"
#: A stage's repeat progress lines closer together than this are not each written; its next line,
#: its finish or the next stage boundary carries the newer count. A stage's first line always is.
MIN_WRITE_INTERVAL = 1.0


def run_status_path(data_dir: Path) -> Path:
    return data_dir / FILE_NAME


class RunStatus:
    def __init__(self, data_dir: Path, *, console: Console | None = None) -> None:
        self.path = run_status_path(data_dir)
        self._console = console
        self._lock = threading.Lock()
        self._doc: dict[str, Any] = {
            "schema": SCHEMA,
            "pid": os.getpid(),
            "run_id": None,
            "state": "running",
            "started_at": utcnow().isoformat(),
            "updated_at": None,
            "ended_at": None,
            "fatal": None,
            "stages": [],
            "active": {},
            "write_failures": 0,
        }
        self._last_write: float | None = None
        self._ended = False

    @property
    def write_failures(self) -> int:
        return int(self._doc["write_failures"])

    def begin(self) -> None:
        with self._lock:
            self._write()

    def set_run(self, run_id: int) -> None:
        with self._lock:
            self._doc["run_id"] = run_id
            self._write()

    def stage_done(self, name: str, seconds: float) -> None:
        """A pipeline stage ended. Progress counters still open are dropped with it: a stage that
        raised never sends its finish line, and a counter still running sends its next one."""
        with self._lock:
            self._doc["stages"].append({"name": name, "seconds": round(seconds, 1)})
            self._doc["active"] = {}
            self._write()

    def progress(self, update: ProgressUpdate) -> None:
        with self._lock:
            if self._ended:  # a thread the run left behind (the lane fetch) writes nothing more
                return
            if update.finished:
                self._doc["active"].pop(update.stage, None)
            else:
                new_stage = update.stage not in self._doc["active"]
                self._doc["active"][update.stage] = {
                    "done": update.done,
                    "total": update.total,
                    "elapsed_seconds": round(update.elapsed_seconds, 1),
                    "remaining_seconds": (
                        None if update.remaining_seconds is None
                        else round(update.remaining_seconds, 1)
                    ),
                    "item": update.item,
                }
                last = self._last_write
                if not new_stage and last is not None and monotonic() - last < MIN_WRITE_INTERVAL:
                    return
            self._write()

    def end(self, *, fatal: str | None) -> None:
        with self._lock:
            self._doc["state"] = "failed" if fatal is not None else "ok"
            self._doc["fatal"] = fatal
            self._doc["ended_at"] = utcnow().isoformat()
            self._doc["active"] = {}
            self._ended = True
            if not self._write():
                # The file on disk still says `running`: a viewer would show a finished run as
                # live, then as stopped. No file says nothing, which is true.
                try:
                    self.path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001, S110 - never fail the run over its status
                    pass

    def _write(self) -> bool:
        self._last_write = monotonic()
        self._doc["updated_at"] = utcnow().isoformat()
        doc = {**self._doc, "active": [{"stage": k, **v} for k, v in self._doc["active"].items()]}
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            temp.write_text(json.dumps(doc), encoding="utf-8")
            os.replace(temp, self.path)  # a reader sees the old file or the new one, never half
            return True
        except Exception as exc:  # noqa: BLE001 - a status write must never fail the run
            self._doc["write_failures"] += 1
            if self._doc["write_failures"] == 1 and self._console is not None:
                try:  # the console can fail too (a closed log): saying so must not raise either
                    self._console.print(
                        f"  ! run status not written ({self.path}): {exc}", markup=False
                    )
                except Exception:  # noqa: BLE001, S110
                    pass
            return False


@contextmanager
def reporting_run_status(data_dir: Path, console: Console | None) -> Iterator[RunStatus]:
    """Report this process's run to `<data_dir>/run-status.json` while the block runs.

    Every `StageProgress` in the process feeds it. The caller ends it with `RunStatus.end`; a
    block left by an exception ends it as failed, naming the exception."""
    status = RunStatus(data_dir, console=console)
    status.begin()
    with progress_sink(status.progress):
        try:
            yield status
        except BaseException as exc:
            status.end(fatal=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
            raise


_MAX_PID = 2**31 - 1


def _pid_alive(pid: int) -> bool:
    if not 0 < pid <= _MAX_PID:
        return False  # not a pid this machine can have
    if sys.platform == "win32":
        # `os.kill` on Windows TERMINATES the process for any signal but the two console events,
        # so signal 0 would kill the run it asks about. Not checked there: a killed run reads live.
        return True
    try:
        os.kill(pid, 0)  # signal 0 sends nothing on POSIX: it only asks whether the process exists
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, under another user
    except (OverflowError, ValueError, OSError):
        return False  # not a pid this machine can have
    return True


def _is_number(value: object) -> bool:
    # finite: `json` reads `1e999` and `Infinity` as inf, which the API cannot serialise back
    return type(value) in (int, float) and math.isfinite(cast(float, value))


def _well_formed(doc: object) -> bool:
    """Every field the viewer reads, with its type: a document that passes renders."""
    if not isinstance(doc, dict):
        return False
    stages, active = doc.get("stages"), doc.get("active")
    return (
        "unreadable" not in doc  # the reader's own failure key, never the writer's
        and doc.get("schema") == SCHEMA
        and doc.get("state") in ("running", "ok", "failed")
        and type(doc.get("pid")) is int
        and (doc.get("run_id") is None or type(doc.get("run_id")) is int)
        and isinstance(doc.get("started_at"), str)
        and all(doc.get(k) is None or isinstance(doc.get(k), str)
                for k in ("updated_at", "ended_at", "fatal"))
        and type(doc.get("write_failures")) is int
        and isinstance(stages, list)
        and all(isinstance(s, dict) and isinstance(s.get("name"), str)
                and _is_number(s.get("seconds")) for s in stages)
        and isinstance(active, list)
        and all(
            isinstance(a, dict) and isinstance(a.get("stage"), str)
            and type(a.get("done")) is int and type(a.get("total")) is int
            and _is_number(a.get("elapsed_seconds"))
            and (a.get("remaining_seconds") is None or _is_number(a.get("remaining_seconds")))
            and (a.get("item") is None or isinstance(a.get("item"), str))
            for a in active
        )
    )


def read_run_status(data_dir: Path) -> dict[str, Any] | None:
    """The status the last run wrote, with `alive`: whether a `running` run's process still exists.

    None when no run has written one. A file that cannot be read or is not this schema answers
    `{"unreadable": <why>}`, never None: a status that cannot be read is a monitoring failure, not a
    silence (the companions' rule, T294). A `running` run whose process is gone was killed before it
    could say it ended. A recycled pid would read as alive; nothing here can tell the two apart.
    """
    try:
        doc: object = json.loads(run_status_path(data_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"unreadable": f"run status could not be read: {exc}"}
    if not isinstance(doc, dict) or not _well_formed(doc):
        return {"unreadable": f"run status is not {SCHEMA}"}
    doc["alive"] = doc["state"] == "running" and _pid_alive(doc["pid"])
    return doc
