"""boardwatch doctor — connectivity, per-board health + freshness, DB integrity (§2.3).

Runtime is healthy-path-only: ~15 boards ≈ seconds when healthy; DEAD/ERROR/
UNREACHABLE paths can take minutes (tenacity retries + timeouts)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from importlib.metadata import version as package_version
from pathlib import Path, PurePath, PurePosixPath

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from sqlalchemy import Connection, select, text

from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.cli.context import build_context
from boardwatch.cli.run_cmd import DEFAULT_OUT_ROOT
from boardwatch.core.clock import utcnow
from boardwatch.delivery.queue import DEFAULT_QUEUE_ROOT
from boardwatch.eligibility.preflight import current_identity
from boardwatch.notify.delivery_drought import window_run_ids
from boardwatch.scan.coordinator import ScanLockHeldError, default_providers, scan_lease
from boardwatch.scan.health import probe_health
from boardwatch.store import tables
from boardwatch.store.db import DB_FILENAME, db_revision, schema_revision
from boardwatch.store.eligibility_archive import superseded_ratio
from boardwatch.store.queries import RUN_RUNNING, last_complete_scan_ages, reap_stale_runs

console = Console()

_TECTONIC_MIN_VERSION = (0, 15, 0)

#: An `eligibility archive` is due when it would move more than this many times the current
#: identity's inputs (T557). `_ARCHIVE_KEEP` is that command's own `--keep` default.
_ARCHIVE_DUE_RATIO = 4
_ARCHIVE_KEEP = 2


def _format_bytes(value: int | None) -> str:
    """One plain size for the store line: bytes below a KiB, else one decimal above."""
    if value is None:
        return "unknown"
    if value < 1024:
        return f"{value} B"
    units = ("KiB", "MiB", "GiB", "TiB")
    size = float(value)
    for unit in units:
        size /= 1024
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}"
    raise AssertionError("unreachable")  # pragma: no cover


@dataclass(frozen=True)
class StoreVolumeCheck:
    """Where the store lives, how big it is, and what room its drive has (T289).

    ``resolved_dir`` is the folder that really holds the database, after symlinks. ``store_bytes``
    is the database file plus its ``-wal`` when present, or ``None`` when unreadable
    (printed as ``unknown``, never 0). ``free_bytes`` is ``shutil.disk_usage``'s
    free space, or ``None`` when that call fails. ``low_space`` is true only when
    both are known and free is strictly below the store size — equal is enough.
    ``volume_name`` is the ``/Volumes/<name>`` mount name on macOS, else ``None``.
    """

    resolved_dir: Path
    store_bytes: int | None
    free_bytes: int | None
    low_space: bool
    volume_name: str | None


def _mount_point(path: Path) -> Path:
    """Walk up from ``path`` to the mount point (the first ancestor ``os.path.ismount``)."""
    current = path
    while not os.path.ismount(current):
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def _volume_name(mount: PurePath, *, platform: str) -> str | None:
    """The ``/Volumes/<name>`` drive name, on macOS only.

    ``mount`` is a real path; on a non-darwin host (Linux/Windows CI) a real
    ``/Volumes/...`` path does not resolve, so the name is read from the POSIX
    form and gated on ``platform`` rather than on the host filesystem.
    """
    if platform != "darwin":
        return None
    parts = PurePosixPath(mount.as_posix()).parts
    return parts[2] if len(parts) >= 3 and parts[:2] == ("/", "Volumes") else None


def _store_bytes(db_path: Path) -> int | None:
    """Database + ``-wal`` size, or ``None`` when any present file cannot be sized.

    A missing ``-wal`` contributes nothing (it is normally absent after a clean
    close); a missing database or an unreadable file is ``None``, which the
    caller prints as ``unknown`` rather than a misleading 0.
    """
    total = 0
    for candidate in (db_path, db_path.with_name(db_path.name + "-wal")):
        try:
            total += os.stat(candidate).st_size
        except FileNotFoundError:
            if candidate == db_path:
                return None
        except OSError:
            return None
    return total


def check_store_volume(data_dir: Path, *, platform: str) -> StoreVolumeCheck:
    """Where the store really is, and whether its drive has room for a copy of it.

    The database file is followed, not only its folder: either can be a link to another drive.
    ``realpath`` never raises, and an unreadable size or free space reads as ``None``.
    """
    db_path = Path(os.path.realpath(data_dir / DB_FILENAME))
    resolved = db_path.parent
    store_bytes = _store_bytes(db_path)
    try:
        free_bytes: int | None = shutil.disk_usage(resolved).free
    except OSError:
        free_bytes = None
    low_space = (
        store_bytes is not None and free_bytes is not None and free_bytes < store_bytes
    )
    return StoreVolumeCheck(
        resolved_dir=resolved,
        store_bytes=store_bytes,
        free_bytes=free_bytes,
        low_space=low_space,
        volume_name=_volume_name(_mount_point(resolved), platform=platform),
    )


def _protected_folder(path: PurePosixPath, home: PurePosixPath) -> PurePosixPath | None:
    """The TCC-protected folder ``path`` sits in, or ``None``.

    Matching is on whole path parts, so a sibling that only shares a name
    prefix (``~/Documents-old``) never matches ``~/Documents``.
    """
    if len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes"):
        return PurePosixPath(*path.parts[:3])
    for name in ("Desktop", "Documents", "Downloads", "Library/Mobile Documents"):
        prefix = home / name
        if path.is_relative_to(prefix):
            return prefix
    return None


def background_permission_folders(
    paths: Iterable[PurePath], *, home: PurePath, platform: str
) -> list[PurePosixPath]:
    """Deduplicated TCC-protected folders among ``paths``, in first-seen order (macOS only).

    The path logic stays on ``PurePosixPath`` so the verdict is identical on Linux
    and Windows CI, where ``/Volumes`` and ``~/Desktop`` do not resolve as given.
    """
    if platform != "darwin":
        return []
    found: list[PurePosixPath] = []
    for path in paths:
        folder = _protected_folder(
            PurePosixPath(path.as_posix()), PurePosixPath(home.as_posix())
        )
        if folder is not None and folder not in found:
            found.append(folder)
    return found


@dataclass(frozen=True)
class TectonicCheck:
    available: bool
    version: str | None
    failed: bool  # missing/broken binary — contributes to doctor's non-zero exit
    warning: str | None  # below-floor version warning (not a failure)
    detail: str  # install guidance (failure) or a human-readable status line


def check_tectonic() -> TectonicCheck:
    """Probe for the tectonic binary (résumé PDF gate, Increment-1). Missing binary is an
    actionable failure; tectonic auto-fetches packages on demand, so a below-floor version
    is a loud warning rather than a hard fail — unlike typst, no exact pin is required."""
    if shutil.which("tectonic") is None:
        detail = (
            "tectonic not found on PATH; install it (`brew install tectonic` / "
            "https://tectonic-typesetting.github.io) to render résumé PDFs"
        )
        return TectonicCheck(
            available=False, version=None, failed=True, warning=None, detail=detail
        )
    result = subprocess.run(["tectonic", "--version"], capture_output=True, text=True)
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout)
    version = match.group(0) if match else None
    if result.returncode != 0 or match is None:
        # a present binary that fails to run (wrong arch, corrupt install, ...) is exactly
        # as broken as a missing one — the PDF gate cannot use it either way
        detail = (
            f"tectonic --version failed (exit {result.returncode}); reinstall tectonic "
            "— required for the résumé PDF gate"
        )
        return TectonicCheck(
            available=True, version=version, failed=True, warning=None, detail=detail
        )
    parsed = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    warning = None
    # tuple compare — a string compare mis-orders "0.9.0" < "0.15.0"
    if parsed < _TECTONIC_MIN_VERSION:
        floor = ".".join(str(p) for p in _TECTONIC_MIN_VERSION)
        warning = f"tectonic version is {version}, below the recommended {floor} floor"
    return TectonicCheck(
        available=True, version=version, failed=False, warning=warning, detail=f"tectonic {version}"
    )


def check_pdfinfo() -> bool:
    """Is poppler's `pdfinfo` on PATH? Missing is an actionable failure, same as tectonic.

    It *was* a hard dependency wearing a soft failure, which is why this probe exists:
    `_pdf_page_count` (`reports/tailor.py`) returned `None` when the binary was absent and
    `_default_runner` laundered that into `COMPILE_FAILED` for **every** lead, so a user with
    tectonic but no poppler got an empty run every morning and the cause was never named. D-204
    lifted the check into `_default_runner`, where a missing `pdfinfo` is now `BINARY_MISSING` —
    run-level fatal, exactly like tectonic. The probe stays because naming a missing binary
    before a run beats aborting partway through one.
    """
    return shutil.which("pdfinfo") is not None


def _integrity_check(conn: Connection) -> str:
    """PRAGMA integrity_check result ('ok' on a healthy DB). A module-level seam so tests
    can force a corruption result without writing bad SQLite pages."""
    return str(conn.execute(text("PRAGMA integrity_check")).scalar_one())


def doctor(ctx: typer.Context, offline: bool = typer.Option(False, "--offline")) -> None:
    """Connectivity, board health and freshness, and database integrity checks."""
    # ensure=False (context.py supports it): doctor must INSPECT the schema, never migrate it —
    # otherwise a corrupted/absent revision would be silently upgraded before we could report it
    app_ctx = build_context(ctx.obj, ensure=False)

    with refuse_unreadable_store(console.print), app_ctx.engine.connect() as conn:
        revision = db_revision(conn)
    schema_ok = revision == schema_revision()
    if revision is None:  # absent/unversioned schema — report and stop before probing
        console.print(f"boardwatch {package_version('boardwatch')}")
        console.print("schema: ABSENT (run a boardwatch command that initializes the database)")
        raise typer.Exit(code=1)

    report = probe_health(app_ctx.engine, app_ctx.settings, offline=offline)

    # P3 slice 2 (D-046): the operator-facing drain. Reports and reaps in the same call —
    # idempotent, safe to invoke anytime — so a stale `running` row never needs a separate
    # command to clear. Swallowed and logged, mirroring `runner.py`'s guard on the same call:
    # `doctor` must stay usable (print its diagnostics, compute its exit code) even when the
    # write contends with a concurrent `run` under the busy_timeout and raises.
    #
    # T166: the reap alone — not the rest of `doctor` — takes T133's one scan-lease acquisition
    # point. A pipeline holds that lease for its whole run, so while anyone holds it the "stale"
    # row can be that live run, older than `reap_stale_after_hours` and still working. A held
    # lease skips the reap with one plain line; the exit code is unaffected, never a crash.
    try:
        with scan_lease(app_ctx.settings):
            reaped = reap_stale_runs(
                app_ctx.engine, older_than=timedelta(hours=app_ctx.settings.reap_stale_after_hours)
            )
    except ScanLockHeldError:
        reaped = []
        console.print("a run holds the scan lease; stale-run reap skipped", markup=False)
    except Exception as exc:  # noqa: BLE001 - never block doctor's own diagnostics
        reaped = []
        console.print(f"  ! stale-run reap failed: {exc}", markup=False)
    if reaped:
        console.print(
            f"[yellow]reaped {len(reaped)} stale run(s) (running with no terminal status "
            f"for > {app_ctx.settings.reap_stale_after_hours}h): {reaped}[/yellow]"
        )

    with app_ctx.engine.connect() as conn:
        ages = last_complete_scan_ages(conn)
        watches = conn.execute(
            select(tables.companies).where(tables.companies.c.watched.is_(True))
        ).all()
        running = conn.execute(
            select(tables.runs.c.id).where(tables.runs.c.finished_at.is_(None))
        ).first()
        # The inverse combination, and it is an INVARIANT rather than a state: every writer that
        # stamps `finished_at` stamps `status` in the same UPDATE (`record_scan_run(finished=True)`,
        # `finish_run`, `reap_stale_runs`), so no write path can leave a row `running` once it is
        # closed. `p0_run_status`'s `DEFAULT 'running'` backfill produced exactly that and no drain
        # could reach it — `reap_stale_runs` requires `finished_at IS NULL`. Repaired by
        # `runs_status_backfill_repair`; asserted here so a second one is loud instead of inert.
        unreachable = conn.execute(
            select(tables.runs.c.id)
            .where(tables.runs.c.status == RUN_RUNNING)
            .where(tables.runs.c.finished_at.is_not(None))
        ).all()
        integrity = _integrity_check(conn)

    # connectivity: offline renders "not checked" for EVERY registered provider (not just those
    # with watches — the offline contract); online renders the probed result
    conn_table = Table("provider", "reachable")
    if offline:
        for provider in sorted(default_providers()):
            conn_table.add_row(provider, "not checked")
    else:
        for c in report.connectivity:
            if c.from_fallback and c.fallback_status is None:
                # no watched board AND no catalog entry to probe (Workday ships none by
                # design, rule R8): nothing was checked, so "NO" would be a false negative
                conn_table.add_row(c.provider, "not checked (no registry entry)")
                continue
            label = "yes" if c.reachable else "NO"
            conn_table.add_row(c.provider, label + (" (fallback)" if c.from_fallback else ""))
    console.print(conn_table)

    # per-board health + freshness; freshness renders an AGE (duration), not a raw timestamp;
    # offline renders the STORED columns (last_health + last_ok_at)
    now = utcnow()
    health_table = Table("board", "last_health", "last_ok_at", "last_complete_scan_age")
    for w in watches:
        stored = " (stored)" if offline else ""
        ts = ages.get(w.id)
        age = "never" if ts is None else f"{(now - ts).days}d ago"
        health_table.add_row(
            f"{w.provider}:{w.slug}", (w.last_health or "—") + stored,
            str(w.last_ok_at or "—"), age,
        )
    console.print(health_table)
    if any(w.provider == "smartrecruiters" and w.last_health == "empty" for w in watches):
        console.print(
            "\n[dim]* SmartRecruiters returns an empty board for unknown companies, so "
            "'empty' here is unverifiable — it may be a typo'd slug.[/dim]"
        )
    if report.migrations:
        # A dead/empty watched board often means the company moved its board to another ATS, not
        # that it stopped hiring. Suggest-only: the operator re-points the watch (the same
        # human-in-the-loop rule `companies discover`/`import` follow). Informational — this does
        # NOT set the exit code; the dead board it derives from already did.
        console.print(
            "\n[yellow]Possible board migrations[/yellow] (a watched board is unhealthy, but the "
            "same company is live on another provider):"
        )
        for m in report.migrations:
            console.print(f"  {m.old_provider}:{m.old_slug}", markup=False)
            console.print(f"    → [green]{m.new_provider}:{m.new_slug}[/green] is OK. Re-point:")
            console.print(
                f"      boardwatch companies remove {m.old_provider}:{m.old_slug} && "
                f"boardwatch companies add {m.new_provider}:{m.new_slug}",
                markup=False,
            )
    if running:
        # Deliberately not "a scan is in progress": since run attribution landed, an
        # unfinished run is also a `boardwatch run` still tailoring, or a standalone
        # eligibility pass still judging. Naming it a scan sent users looking for a held
        # scan lock that is in fact free.
        console.print(f"[yellow]a run is in progress (run {running.id})[/yellow]")
    if unreachable:
        ids = [row.id for row in unreachable]
        console.print(
            f"[red]{len(ids)} run(s) are '{RUN_RUNNING}' with finished_at set, which no write "
            f"path can produce: {ids}. This is a schema-backfill artifact or direct database "
            f"surgery, and no reaper can drain it — `reap_stale_runs` requires finished_at "
            f"IS NULL. Run the migrations (`runs_status_backfill_repair` repairs it).[/red]"
        )

    # schema check compares the DB's applied revision against the code's expected script head
    schema_ok = revision == schema_revision()
    integrity_ok = integrity == "ok"
    console.print(f"boardwatch {package_version('boardwatch')}")
    console.print(
        f"integrity: {integrity} · schema: "
        f"{'ok' if schema_ok else f'MISMATCH (db={revision}, code={schema_revision()})'}"
    )

    tectonic_check = check_tectonic()
    console.print(f"tectonic: {tectonic_check.version or 'NOT FOUND'}")
    if tectonic_check.failed:
        console.print(f"[red]{tectonic_check.detail}[/red]")
    elif tectonic_check.warning:
        console.print(f"[yellow]{tectonic_check.warning}[/yellow]")

    pdfinfo_ok = check_pdfinfo()
    console.print(f"pdfinfo (poppler): {'found' if pdfinfo_ok else 'NOT FOUND'}")
    if not pdfinfo_ok:
        console.print(
            "[red]pdfinfo not found on PATH; install poppler (`brew install poppler` / "
            "`apt-get install poppler-utils`) — without it every résumé fails its page-count "
            "gate and no leads are built[/red]"
        )

    # T42. Off by default, so a report with `gate.enabled = False` prints nothing and cannot
    # fail doctor — checking a binary the pipeline will never invoke would be a false alarm.
    # When armed, a missing `claude` is an actionable failure the same way a missing tectonic
    # is: the gate stage would fail open on every batch (D-074) rather than crash, but a
    # doctor run that stayed silent about it would let that ship unnoticed.
    claude_gate_ok = True
    if app_ctx.settings.gate.enabled:
        claude_gate_ok = shutil.which("claude") is not None
        console.print(f"claude (gate): {'found' if claude_gate_ok else 'NOT FOUND'}")
        if not claude_gate_ok:
            console.print(
                "[red]gate.enabled is true but `claude` is not on PATH; the gate stage will "
                "fail open on every batch until it is installed and logged in under "
                "gate.claude_config_dir[/red]"
            )

    # T289: where the store lives and whether a background job may reach it. Plain words,
    # after every check above, and never part of `failed`: neither fact means something is broken.
    store_check = check_store_volume(app_ctx.settings.data_dir, platform=sys.platform)
    # Text(...) carries the string literally: rich parses markup only in str renders and
    # Text.from_markup, so a `[red]` folder name can never be read as a style.
    console.print(
        Text(
            f"store: {store_check.resolved_dir} · {_format_bytes(store_check.store_bytes)} · "
            f"{_format_bytes(store_check.free_bytes)} free"
        )
    )
    if store_check.low_space:
        console.print(
            "[yellow]The drive holding the store has less free space than the store itself. "
            "An upgrade that rewrites the store needs about that much: free some space "
            "before upgrading.[/yellow]"
        )
    if store_check.volume_name is not None:
        console.print(
            Text(
                "The store is on the drive "
                f"`{store_check.volume_name}`. A scheduled run cannot work while that "
                "drive is not connected."
            )
        )
    for folder in background_permission_folders(
        (
            store_check.resolved_dir,
            *(
                Path(os.path.realpath(folder))
                for folder in (app_ctx.settings.config_dir, DEFAULT_OUT_ROOT, DEFAULT_QUEUE_ROOT)
            ),
        ),
        home=Path(os.path.realpath(Path.home())),
        platform=sys.platform,
    ):
        note = Text(
            "macOS asks before a background job may use "
            f"`{folder}`. If a scheduled run stops there, open System Settings > "
            "Privacy & Security > Files & Folders (removable drives: the same page) and "
            "allow the program that starts boardwatch. doctor cannot read that setting."
        )
        console.print(note, style="dim")

    # T557. Old rule results pile up and slow every run's reports. A warning, never `failed`.
    if schema_ok:
        try:
            with app_ctx.engine.connect() as conn:
                identity = current_identity(conn, app_ctx.settings)
                window = window_run_ids(conn)
            ratio = 0.0 if identity is None else superseded_ratio(
                app_ctx.engine, identity, _ARCHIVE_KEEP, min(window) if window else None
            )
        except Exception as exc:  # noqa: BLE001 - never block doctor's own diagnostics
            console.print(f"  ! archive check failed: {exc}", markup=False)
        else:
            if ratio > _ARCHIVE_DUE_RATIO:
                console.print(
                    "[yellow]An eligibility archive is due: old rule results are about "
                    f"{ratio:.1f} times the current ones. Run `boardwatch eligibility archive "
                    f"--keep {_ARCHIVE_KEEP} --apply`; to shrink the store file, run VACUUM "
                    "afterwards while no run is active.[/yellow]"
                )

    failed = (
        report.actionable
        or not integrity_ok
        or not schema_ok
        or tectonic_check.failed
        or not pdfinfo_ok
        or not claude_gate_ok
        or bool(unreachable)
    )
    raise typer.Exit(code=1 if failed else 0)
