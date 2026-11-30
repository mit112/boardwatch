"""T287: the live run-status file — what the runner writes while a run goes, and how it is read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from boardwatch.pipeline import run_status as rs
from boardwatch.pipeline.progress import StageProgress
from boardwatch.pipeline.run_status import (
    RunStatus,
    read_run_status,
    reporting_run_status,
    run_status_path,
)


def _doc(data_dir: Path) -> dict[str, object]:
    return json.loads(run_status_path(data_dir).read_text(encoding="utf-8"))


def test_every_stage_progress_in_the_process_reaches_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rs, "MIN_WRITE_INTERVAL", 0.0)  # every line written; the next test owns it
    with reporting_run_status(tmp_path, None) as status:
        assert _doc(tmp_path)["state"] == "running"  # written before any stage, so a run is seen
        status.set_run(42)
        progress = StageProgress("tailor", 10, every=1)
        progress.advance(item="Acme")
        doc = _doc(tmp_path)
        assert doc["run_id"] == 42
        assert doc["active"] == [{
            "stage": "tailor", "done": 1, "total": 10, "item": "Acme",
            "elapsed_seconds": doc["active"][0]["elapsed_seconds"],  # type: ignore[index]
            "remaining_seconds": doc["active"][0]["remaining_seconds"],  # type: ignore[index]
        }]
        progress.finish()
        assert _doc(tmp_path)["active"] == []  # a finished counter leaves the panel
        status.stage_done("tailor", 12.34)
        status.end(fatal=None)
    doc = _doc(tmp_path)
    assert (doc["state"], doc["fatal"], doc["stages"]) == (
        "ok", None, [{"name": "tailor", "seconds": 12.3}]
    )
    assert doc["ended_at"] is not None and doc["pid"] == os.getpid()
    # outside the block no StageProgress writes here any more
    StageProgress("later", 3, every=1).advance()
    assert _doc(tmp_path) == doc


def test_a_stage_boundary_drops_counters_that_never_finished(tmp_path: Path) -> None:
    with reporting_run_status(tmp_path, None) as status:
        StageProgress("eligibility", 5, every=1).advance()  # its stage raised: no finish line
        status.stage_done("eligibility", 1.0)
        assert _doc(tmp_path)["active"] == []
        status.end(fatal=None)


def test_progress_lines_closer_than_the_interval_wait_for_the_next_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(rs, "monotonic", lambda: now[0])
    with reporting_run_status(tmp_path, None) as status:
        progress = StageProgress("scan", 100, every=1)  # a stage's first line is always written
        progress.advance()  # a repeat line inside the interval waits
        assert _doc(tmp_path)["active"][0]["done"] == 0  # type: ignore[index]
        now[0] += rs.MIN_WRITE_INTERVAL
        progress.advance()
        assert _doc(tmp_path)["active"][0]["done"] == 2  # type: ignore[index]
        status.end(fatal=None)


def test_a_failed_write_never_fails_the_run_and_is_counted(tmp_path: Path) -> None:
    out = StringIO()
    missing = tmp_path / "gone"  # no such directory: every write fails
    with reporting_run_status(missing, Console(file=out, width=200)) as status:
        StageProgress("scan", 3, every=1).advance()
        status.stage_done("scan", 1.0)
        status.end(fatal=None)
    assert status.write_failures >= 3
    assert out.getvalue().count("run status not written") == 1  # said once, not per write
    assert not missing.exists()


def test_a_run_that_raises_ends_failed_naming_the_exception(tmp_path: Path) -> None:
    with pytest.raises(KeyboardInterrupt), reporting_run_status(tmp_path, None):
        raise KeyboardInterrupt
    with pytest.raises(RuntimeError), reporting_run_status(tmp_path, None):
        raise RuntimeError("store locked")
    doc = _doc(tmp_path)
    assert (doc["state"], doc["fatal"]) == ("failed", "RuntimeError: store locked")


def test_a_run_ends_failed_with_its_fatal(tmp_path: Path) -> None:
    status = RunStatus(tmp_path)
    status.begin()
    status.end(fatal="cohort incomplete")
    assert (_doc(tmp_path)["state"], _doc(tmp_path)["fatal"]) == ("failed", "cohort incomplete")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not check the pid (D-720)")
def test_reading_tells_a_live_run_from_a_killed_one(tmp_path: Path) -> None:
    assert read_run_status(tmp_path) is None  # no run has written one: nothing to show

    status = RunStatus(tmp_path)
    status.begin()
    assert read_run_status(tmp_path)["alive"] is True  # type: ignore[index]  # this process

    gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    doc = _doc(tmp_path) | {"pid": int(gone.stdout)}  # a process that has exited
    run_status_path(tmp_path).write_text(json.dumps(doc), encoding="utf-8")
    read = read_run_status(tmp_path)
    assert read is not None and (read["state"], read["alive"]) == ("running", False)

    status.end(fatal=None)
    assert read_run_status(tmp_path)["alive"] is False  # type: ignore[index]  # ended


@pytest.mark.parametrize("body", ["{", "[]", json.dumps({"schema": "other/1"}),
                                  json.dumps({"schema": rs.SCHEMA, "state": "odd", "pid": 1})])
def test_an_unreadable_status_is_said_never_silent(tmp_path: Path, body: str) -> None:
    run_status_path(tmp_path).write_text(body, encoding="utf-8")
    read = read_run_status(tmp_path)
    assert read is not None and "unreadable" in read


class _BrokenConsole(Console):
    def print(self, *args: object, **kwargs: object) -> None:  # type: ignore[override]
        raise OSError("log closed")


def test_saying_a_write_failed_cannot_fail_the_run_either(tmp_path: Path) -> None:
    with reporting_run_status(tmp_path / "gone", _BrokenConsole()) as status:
        StageProgress("scan", 3, every=1).advance()
        status.end(fatal=None)
    assert status.write_failures >= 2


def test_a_counter_left_behind_by_an_ended_run_writes_into_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rs, "MIN_WRITE_INTERVAL", 0.0)
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with reporting_run_status(first, None) as status:
        lingering = StageProgress("lanes fetched", 4, every=1)  # the lane thread's, never joined
        status.end(fatal=None)
    ended = _doc(first)
    with reporting_run_status(second, None) as status:
        lingering.advance()
        assert _doc(second)["active"] == []  # not the next run's counter
        status.end(fatal=None)
    assert _doc(first) == ended  # nor rewritten into the run that ended


def test_an_end_that_cannot_be_written_leaves_no_running_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = RunStatus(tmp_path)
    status.begin()
    assert _doc(tmp_path)["state"] == "running"

    def refuse(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rs.os, "replace", refuse)
    status.end(fatal=None)
    assert not run_status_path(tmp_path).exists()  # nothing, rather than a live-looking lie


def test_on_windows_the_reader_never_signals_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = RunStatus(tmp_path)
    status.begin()

    def kill(*_: object) -> None:
        raise AssertionError("os.kill terminates a process on Windows")

    monkeypatch.setattr(rs.sys, "platform", "win32")
    monkeypatch.setattr(rs.os, "kill", kill)
    assert read_run_status(tmp_path)["alive"] is True  # type: ignore[index]


def _planted(tmp_path: Path, **over: object) -> None:
    status = RunStatus(tmp_path)
    status.begin()
    run_status_path(tmp_path).write_text(json.dumps(_doc(tmp_path) | over), encoding="utf-8")


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("pid", [0, -1, 10**30])
def test_a_pid_no_machine_can_have_reads_as_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, pid: int
) -> None:
    monkeypatch.setattr(rs.sys, "platform", platform)
    _planted(tmp_path, pid=pid)
    read = read_run_status(tmp_path)
    assert read is not None and read["alive"] is False


@pytest.mark.parametrize("over", [
    {"stages": None}, {"active": "x"}, {"active": [{"stage": "scan"}]},
    {"stages": [{"name": "scan"}]}, {"run_id": "7"}, {"started_at": None},
    {"stages": [{"name": "scan", "seconds": float("inf")}]}, {"unreadable": {}},
], ids=["no-stages", "active-not-list", "active-row", "stage-row", "run-id", "started",
        "infinite", "reader-key"])
def test_a_document_the_page_could_not_render_is_unreadable(
    tmp_path: Path, over: dict[str, object]
) -> None:
    _planted(tmp_path, **over)
    assert read_run_status(tmp_path) == {"unreadable": f"run status is not {rs.SCHEMA}"}
