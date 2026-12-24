"""T371 end to end: a real offline replay, through the CLI in a subprocess, writes only inside its arm."""

from __future__ import annotations

import gc
import json
import os
import socket
import sqlite3
import sys
import threading
import warnings
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from boardwatch.store.db import get_engine
from tests.pipeline.test_pipeline_run import _ready
from tests.unit.test_replay import _fingerprint
from tools import replay
from tools.replay import Source

BOARDWATCH = Path(sys.executable).with_name("boardwatch")

# The harness is POSIX-only (`main` refuses on Windows: `os.kill(pid, 0)` terminates there).
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the replay harness is POSIX-only")


class _Proxy:
    """Stands in for the harness's dead proxy: accepts each connection, counts it and closes it
    at once, so a client that honours proxy variables fails fast and is seen doing it."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.sock.settimeout(0.1)
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self.sock.close()


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Proxy]:
    listening = _Proxy()
    monkeypatch.setattr(replay, "DEAD_PROXY", listening.url)
    yield listening
    listening.close()


def _operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Source:
    """An operator layout seeded through the real CLI, quiet the way a store between runs is.

    HOME is a fresh directory, because the subprocess run sees none of this suite's pins: a run
    flag the harness failed to pass falls back to a default under HOME (`~/boardwatch-queue`,
    `~/boardwatch-applications`, the platform config and data dirs). With the real HOME, a
    mutant that dropped `--queue-root` synced the developer's own queue against this one-posting
    fixture and moved every drained folder back into the apply queue (2026-11-28, T375).
    The operator's Tectonic cache is pinned by path first, since its default is under HOME.
    """
    monkeypatch.setenv("TECTONIC_CACHE_DIR", str(replay.tectonic_cache_source(os.environ)))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    data, config, queue = tmp_path / "live-data", tmp_path / "live-config", tmp_path / "live-queue"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    # The seeding CLI calls leave engines whose pooled connections close only when the collector
    # reaches them, and closing a WAL store's last connection deletes its `-wal` and `-shm`.
    # Recorded, the `ResourceWarning` of an unclosed connection keeps a reference to it, so under
    # coverage two of them survived `gc.collect()` and held the source's `-shm` mapped through the
    # whole test (T500: a loaded gate then saw its mtime move). Ignored, they die here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        _ready(data)
        # The layout this harness is for: `config.toml` names the live store.
        toml = config / "config.toml"
        toml.write_text(f'data_dir = "{data}"\n' + (toml.read_text() if toml.exists() else ""))
        queue.mkdir()
        get_engine(data).dispose()
        gc.collect()
    with closing(sqlite3.connect(data / "boardwatch.db")) as db:
        db.execute("pragma wal_checkpoint(TRUNCATE)")
    held = sorted(p.name for p in data.glob("boardwatch.db-*"))
    assert held == [], f"the source is not quiet, a seeding connection is still open: {held}"
    return Source(data, config, queue)


def test_a_real_offline_replay_writes_only_inside_its_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proxy: _Proxy
) -> None:
    """End to end through the real CLI in a subprocess, which sees none of this suite's
    `BOARDWATCH_*` pins: the harness strips them, so isolation here is the harness's alone."""
    source = _operator(tmp_path, monkeypatch)
    data = source.data_dir
    tectonic = replay.tectonic_cache_source(os.environ)
    before = _fingerprint(*source.dirs())
    tectonic_before = _fingerprint(tectonic) if tectonic.is_dir() else set()

    (arm,) = replay.clone(source, tmp_path / "scratch", ["base"])
    code = replay.run_arm(arm, ["--top", "10"], boardwatch=BOARDWATCH)

    log = (arm / "run.log").read_text()
    assert code == 0, log
    result = json.loads((arm / "result.json").read_text())
    assert result["isolation"].startswith("ok"), result
    funnel = json.loads(replay.funnel_path(arm).read_text())
    assert funnel["leads"], f"the replay delivered nothing, so isolation proves nothing:\n{log}"
    assert all(lead["pdf_built"] for lead in funnel["leads"]), "a warm cache rendered nothing"
    arm_runs = sqlite3.connect(arm / "data" / "boardwatch.db").execute(
        "select count(*) from runs"
    ).fetchone()[0]
    live_runs = sqlite3.connect(f"file:{data / 'boardwatch.db'}?immutable=1", uri=True).execute(
        "select count(*) from runs"
    ).fetchone()[0]
    assert arm_runs == live_runs + 1
    assert _fingerprint(*source.dirs()) == before, "the replay wrote to the source"
    leaked = sorted(str(p) for p in (tmp_path / "home").rglob("*") if "boardwatch" in p.name)
    assert leaked == [], "the replay wrote to a default under HOME"
    assert proxy.connections == 0, "the replay opened a connection through the proxy"
    if tectonic.is_dir():
        assert _fingerprint(tectonic) == tectonic_before, "the replay wrote the operator's cache"


def test_a_cold_tectonic_cache_fails_visibly_through_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proxy: _Proxy
) -> None:
    """The proxy's positive control: an operator with no Tectonic cache gives the arm an empty
    one, every render needs a download, and the download must reach the proxy and fail in the
    run's outcome, not pass unseen."""
    source = _operator(tmp_path, monkeypatch)
    monkeypatch.setenv("TECTONIC_CACHE_DIR", str(tmp_path / "no-cache-here"))

    (arm,) = replay.clone(source, tmp_path / "scratch", ["cold"])
    code = replay.run_arm(arm, ["--top", "10"], boardwatch=BOARDWATCH)

    log = (arm / "run.log").read_text()
    assert proxy.connections > 0, f"Tectonic never asked the proxy, so it proves nothing:\n{log}"
    assert code == 1, log
    assert "every lead failed to project or tailor" in log
    tectonic_logs = "".join(p.read_text() for p in (arm / "out").rglob("_failed/*.log"))
    assert "this bundle isn't cached, and we couldn't get it from the internet" in tectonic_logs
    with pytest.raises(replay.Refused, match="exited 1"):
        replay.diff_arms(arm, arm)
