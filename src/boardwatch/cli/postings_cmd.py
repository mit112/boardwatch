"""`boardwatch postings reparse-bodies` — re-derive `body_text` from stored `raw_json`.

WHY THIS EXISTS. A provider's body parser can be wrong, and the scan path cannot fix it on its
own: `known_posting_ids` excludes every posting the store already holds from detail fetching, so
a corrected parser only ever reaches NEW postings and the existing rows keep the bad body
indefinitely. The inputs are still on disk — providers persist the raw payload in
`postings.raw_json` — so the repair needs no network at all.

NOT A SCAN. This deliberately does not go through `apply_board`: that writes a `board_scans` row
and needs a `run_id`, which would both invent a run and make `load_board_coverage` count the
company twice. `posting_versions.run_id` is nullable precisely so a non-run writer can append a
version, and this is one. Shaped after `identities backfill`/`reap`: direct store work inside one
transaction, reports by default, writes only under `--apply`, safe to re-run.

CLOSED POSTINGS ARE INCLUDED. A body is wrong regardless of status and a closed posting reopens
(run 127 reopened 18) without ever being re-fetched, so skipping them would leave a bad body that
no later run can reach. Identities are recomputed only for the OPEN ones, which is what
`load_identity_inputs` already scopes itself to.

`postings refetch` is the network half: a row whose stored payload is not the board's own (the
job-apps lane's overwrite, D-500/D-502) cannot be re-derived, only re-read. It re-reads each named
posting from its OWN board and hands the result to `scan.apply.apply_refetched`, the scan's write
path, so no column is written by hand here.

`postings close` / `postings reopen` are the OWNER's closing path (D-630): a listing the owner saw
closed — typically a LinkedIn one no probe reaches — is closed with the native shape under a run
minted for the write, with the owner's evidence recorded beside it (`store/owner_close.py`). The
death probe still owns every closure it measures; this adds the one it cannot.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from contextlib import ExitStack
from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from sqlalchemy import Engine, literal, select

from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.cli.context import AppContext, build_context
from boardwatch.core.clock import utcnow
from boardwatch.core.normalize import content_hash
from boardwatch.core.politeness import Fetcher
from boardwatch.core.posting_identity import compute_identities
from boardwatch.core.settings import Settings, load_settings
from boardwatch.providers import apple, eightfold, oraclehcm, phenom, smartrecruiters, workday
from boardwatch.providers.base import Provider, RefetchUnsupported, posting_refetcher
from boardwatch.providers.registry import build_providers
from boardwatch.scan.apply import apply_refetched
from boardwatch.scan.coordinator import ScanLockHeldError, scan_lease
from boardwatch.store.body_revision import record_body_revision
from boardwatch.store.db import (
    ensure_schema,
    get_readonly_engine,
    require_current_schema,
    schema_chain,
    write_connection,
)
from boardwatch.store.identity_queries import load_identity_inputs, write_identities
from boardwatch.store.owner_close import OwnerClose, close_postings, plan, reopen_postings
from boardwatch.store.posting_blobs import posting_body, posting_raw
from boardwatch.store.queries import RUN_RUNNING, ensure_run, finish_run
from boardwatch.store.tables import companies, postings, runs


def _detail(raw: dict[str, Any]) -> dict[str, Any]:
    detail = raw.get("detail")
    return detail if "jobapps" not in raw and isinstance(detail, dict) else {}


def _workday_body(raw: dict[str, Any]) -> str:
    info = _detail(raw).get("jobPostingInfo")
    return workday._body_text(info) if isinstance(info, dict) else ""


#: Closed catalog. Use the same body functions as the scan, on the provider's stored detail.
_REPARSERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "apple": lambda raw: apple._body_text(_detail(raw)),
    "eightfold": lambda raw: eightfold._body_text(_detail(raw)),
    "oraclehcm": lambda raw: oraclehcm._body_text(_detail(raw)),
    "phenom": lambda raw: phenom._body_text(_detail(raw)),
    "smartrecruiters": lambda raw: smartrecruiters._body_text(_detail(raw)),
    "workday": _workday_body,
}
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _exact_body_digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _load_reparse_plan(path: Path, provider: str) -> dict[int, tuple[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("provider") != provider:
            raise ValueError("plan provider does not match --provider")
        rows = data.get("rows")
        if not isinstance(rows, dict):
            raise ValueError("plan needs a rows object")
        plan: dict[int, tuple[str, str]] = {}
        for posting_id, pair in rows.items():
            if not isinstance(pair, list) or len(pair) != 2 or not all(
                isinstance(value, str) and _SHA256.fullmatch(value) for value in pair
            ):
                raise ValueError(f"posting {posting_id} needs two SHA-256 digests")
            plan[int(posting_id)] = (pair[0], pair[1])
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(f"invalid reparse plan: {exc}") from None
    return plan

postings_app = typer.Typer(no_args_is_help=True, help="Posting body maintenance.")


@postings_app.command("reparse-bodies")
def reparse_bodies(
    ctx: typer.Context,
    provider: str = typer.Option(..., "--provider", help="Provider whose bodies to re-derive."),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually write. Without it this only reports."
    ),
    plan_file: Path | None = typer.Option(  # noqa: B008
        None, "--plan", help="Limit to rows whose before and after body digests match this plan."
    ),
) -> None:
    """Re-derive `body_text` from stored `raw_json` and record the change as a revision.

    A row is rewritten only when its `content_hash` actually moves, so a second pass reports
    zero. Each rewrite updates `postings.body_text`/`content_hash`, appends a `revised`
    `posting_versions` row with a NULL `run_id`, and — for open postings — rewrites the identity
    rows, because `content_hash` is one of `exact_quad`'s four components.
    """
    reparse = _REPARSERS.get(provider)
    if reparse is None:
        raise typer.BadParameter(
            f"no reparser for {provider!r}; known: {', '.join(sorted(_REPARSERS))}"
        )

    plan = _load_reparse_plan(plan_file, provider) if plan_file is not None else None
    if apply_:
        engine = build_context(ctx.obj).engine
    else:
        settings = load_settings(data_dir=ctx.obj)
        with refuse_unreadable_store(typer.echo):
            require_current_schema(settings.data_dir, schema_chain(), settings.busy_timeout_ms)
        engine = get_readonly_engine(settings.data_dir, settings.busy_timeout_ms)
    now = utcnow()
    changed: list[int] = []
    scanned = skipped = skipped_by_plan = 0

    with ExitStack() as stack:
        conn = stack.enter_context(write_connection(engine) if apply_ else engine.connect())
        if apply_:
            stack.enter_context(conn.begin())  # T134: read-then-write
        rows = stack.enter_context(conn.execute(
            select(postings.c.id, postings.c.content_hash, posting_raw(),
                   posting_body() if plan is not None else literal(None))
            .join(companies, companies.c.id == postings.c.company_id)
            .where(companies.c.provider == provider)
        )).yield_per(256)
        for posting_id, old_hash, raw_json, old_body in rows:
            scanned += 1
            # The stored payload (`posting_blobs.raw`) comes back as the decoded object, not a
            # string. Anything other than a mapping is a payload this drain cannot read.
            if not isinstance(raw_json, dict):
                skipped += 1
                continue
            try:
                body = reparse(raw_json)
            except (AttributeError, KeyError, TypeError, ValueError):
                skipped += 1
                continue
            if not body:
                # No stored payload to re-derive from, or it yields nothing. Leaving the row as
                # it stands is right: an empty body would collide on `content_hash("")` with
                # every other body-less posting at the same company.
                skipped += 1
                continue
            new_hash = content_hash(body)
            if new_hash == old_hash:
                continue
            if plan is not None and (
                not isinstance(old_body, str)
                or plan.get(posting_id) != (_exact_body_digest(old_body), _exact_body_digest(body))
            ):
                skipped_by_plan += 1
                continue
            changed.append(posting_id)
            if not apply_:
                continue
            record_body_revision(
                conn,
                posting_id=posting_id,
                body_text=body,
                content_hash=new_hash,
                captured_at=now,
            )

        identity_rows = 0
        if apply_ and changed:
            for inputs in load_identity_inputs(conn, changed):
                identity_rows += write_identities(
                    conn, inputs.posting_id, compute_identities(inputs), now=now
                )

    verb = "rewrote" if apply_ else "would rewrite"
    typer.echo(
        f"reparse-bodies {provider}: {verb} {len(changed)} of {scanned} posting(s), "
        f"{skipped} without a usable stored payload"
    )
    if plan is not None:
        typer.echo(f"  {skipped_by_plan} skipped by the plan")
    if apply_:
        typer.echo(f"  identity rows touched: {identity_rows}")
    elif changed:
        typer.echo("  re-run with --apply to write.")


class Refetched(StrEnum):
    """What `postings refetch` did, or would do, to one posting. Closed catalog."""

    REVISED = "revised"  # the board's body differs: a `revised` version, hash moved
    REFRESHED = "refreshed"  # same body: `raw_json` and provider fields replaced only
    GONE = "gone"  # the board no longer serves it; reported, never closed from here
    UNSUPPORTED = "unsupported"  # the provider has no `fetch_posting`
    FAILED = "failed"  # the fetch or the parse failed, or the posting is not in the store


def _parse_ids(ids: str | None, ids_file: Path | None) -> list[int]:
    if (ids is None) == (ids_file is None):
        raise typer.BadParameter("give exactly one of --ids or --ids-file")
    text = ids_file.read_text() if ids_file is not None else str(ids)
    try:
        return [int(token) for token in text.replace(",", " ").split()]
    except ValueError as exc:
        raise typer.BadParameter(f"posting ids must be integers: {exc}") from None


def _running_row(engine: Engine) -> int | None:
    """A `running` row in `runs` — ADVISORY only. A killed run leaves one behind until a reap, so
    it cannot tell a live run from a dead one; the scan lease is the exclusion (T222)."""
    with engine.connect() as conn:
        running = conn.execute(select(runs.c.id).where(runs.c.status == RUN_RUNNING)).first()
    return None if running is None else int(running.id)


@postings_app.command("refetch")
def refetch(
    ctx: typer.Context,
    ids: str | None = typer.Option(None, "--ids", help="Comma-separated posting ids."),
    ids_file: Path | None = typer.Option(  # noqa: B008
        None, "--ids-file", help="File of posting ids, one per line or comma-separated."
    ),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually write. Without it this fetches and only reports."
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Process at most N ids."),
) -> None:
    """Re-read named postings from their own board and apply them through the scan's writer.

    Per id: `revised` (body hash moves), `refreshed` (raw_json and fields only), `gone`,
    `unsupported`, `failed`. Without `--apply` every fetch still happens and nothing is written.
    Never closes a posting: `gone` is a report line, the death probe owns closing.
    """
    posting_ids = _parse_ids(ids, ids_file)[:limit]
    # Report-only must not migrate a behind-schema store: `ensure_schema` runs alembic to head, the
    # reason `doctor` and `coverage` pass `ensure=False` (Codex on T210). `--apply` is a write and
    # takes the migration, but inside the lease below, as `run_scan` does: a refused refetch writes
    # nothing, schema included.
    app_ctx = build_context(ctx.obj, ensure=False)
    engine = app_ctx.engine
    with ExitStack() as held_lease:
        if apply_:
            # A run's scan writes the same postings, so `--apply` holds T133's scan lease for the
            # whole command, as `doctor`'s reap does: a run already holding it refuses this repair,
            # and a run starting mid-loop is refused instead. Report-only writes nothing.
            try:
                held_lease.enter_context(scan_lease(app_ctx.settings))
            except ScanLockHeldError as exc:
                typer.echo(f"refetch refused: {exc}")
                raise typer.Exit(code=2) from None
            ensure_schema(engine)
        if (run_id := _running_row(engine)) is not None:
            typer.echo(f"note: run {run_id} is marked running in the runs table")
        _refetch_all(posting_ids, app_ctx.settings, engine, apply_)


def _refetch_all(posting_ids: list[int], settings: Settings, engine: Engine, apply_: bool) -> None:
    with engine.connect() as conn:
        held = {
            row.id: row
            for row in conn.execute(
                select(
                    postings.c.id, postings.c.company_id, postings.c.provider_posting_id,
                    postings.c.content_hash, companies.c.provider, companies.c.slug,
                )
                .join(companies, companies.c.id == postings.c.company_id)
                .where(postings.c.id.in_(posting_ids))
            ).all()
        }
    providers = build_providers()
    fetcher = Fetcher(settings)
    counts = dict.fromkeys(Refetched, 0)
    for posting_id in posting_ids:
        outcome, note = _refetch_one(held.get(posting_id), providers, fetcher, engine, apply_)
        counts[outcome] += 1
        typer.echo(f"  {posting_id}\t{outcome}" + (f"\t{note}" if note else ""))

    verb = "applied" if apply_ else "would apply"
    summary = ", ".join(f"{kind} {counts[kind]}" for kind in Refetched)
    typer.echo(f"refetch: {verb} {len(posting_ids)} posting(s): {summary}")
    if not apply_ and (counts[Refetched.REVISED] or counts[Refetched.REFRESHED]):
        typer.echo("  re-run with --apply to write.")


def _refetch_one(
    row: Any, providers: dict[str, Provider], fetcher: Fetcher, engine: Engine, apply_: bool
) -> tuple[Refetched, str]:
    if row is None:
        return Refetched.FAILED, "no such posting"
    provider = providers.get(row.provider)
    try:
        if provider is None:
            raise RefetchUnsupported(f"provider {row.provider!r} is not a registered board")
        refetcher = posting_refetcher(provider)
    except RefetchUnsupported as exc:
        return Refetched.UNSUPPORTED, str(exc)
    try:
        raw = refetcher.fetch_posting(fetcher, row.slug, row.provider_posting_id)
    except Exception as exc:  # noqa: BLE001 - per-posting isolation: one bad row, not the batch
        return Refetched.FAILED, f"{type(exc).__name__}: {exc}"
    if raw is None:
        return Refetched.GONE, ""
    if raw.provider_posting_id != row.provider_posting_id:
        return Refetched.FAILED, f"board answered for {raw.provider_posting_id!r}"
    outcome = (
        Refetched.REVISED
        if content_hash(raw.body_text) != row.content_hash
        else Refetched.REFRESHED
    )
    if apply_:
        result = apply_refetched(engine, raw, row.company_id, refetcher.board_url(row.slug))
        # The writer's own count, not the prediction above: the two must agree.
        outcome = Refetched.REVISED if result.revised else Refetched.REFRESHED
    return outcome, ""


@postings_app.command("close")
def close(
    ctx: typer.Context,
    evidence: str = typer.Option(
        ...,
        "--evidence",
        help="Why: what you saw and where (e.g. 'LinkedIn: No longer accepting applications').",
    ),
    ids: str | None = typer.Option(None, "--ids", help="Comma-separated posting ids."),
    ids_file: Path | None = typer.Option(  # noqa: B008
        None, "--ids-file", help="File of posting ids, one per line or comma-separated."
    ),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually write. Without it this only reports."
    ),
) -> None:
    """Close named postings on your own observation, with the evidence recorded.

    Per id: `closed`, `unchanged` (already closed) or `missing`. Under `--apply` the closures are
    one transaction under a run of their own. The lead leaves the viewer's lists at once; its
    folder moves to `_closed/` at the next reconcile. A scan that lists the posting again reopens
    it on its own; `postings reopen` is the undo.
    """
    if not evidence.strip():
        raise typer.BadParameter("--evidence must say what you saw")
    posting_ids = _parse_ids(ids, ids_file)
    # Report-only must not migrate the store, exactly as `refetch` (Codex on T210).
    app_ctx = build_context(ctx.obj, ensure=False)
    _owner_close(app_ctx, posting_ids, apply_, close=True, evidence=evidence.strip())


@postings_app.command("reopen")
def reopen(
    ctx: typer.Context,
    ids: str | None = typer.Option(None, "--ids", help="Comma-separated posting ids."),
    ids_file: Path | None = typer.Option(  # noqa: B008
        None, "--ids-file", help="File of posting ids, one per line or comma-separated."
    ),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually write. Without it this only reports."
    ),
) -> None:
    """Reopen named closed postings: the undo for `postings close`.

    Per id: `reopened`, `unchanged` (already open) or `missing`. The death probe may close a
    reopened posting again if it later measures it dead.
    """
    posting_ids = _parse_ids(ids, ids_file)
    app_ctx = build_context(ctx.obj, ensure=False)  # as `close`: report-only never migrates
    _owner_close(app_ctx, posting_ids, apply_, close=False, evidence="")


def _owner_close(
    app_ctx: AppContext, posting_ids: list[int], apply_: bool, *, close: bool, evidence: str
) -> None:
    name = "close" if close else "reopen"
    engine = app_ctx.engine
    if not apply_:
        with engine.connect() as conn:
            outcome = plan(conn, posting_ids, close=close)
        _report(name, outcome, applied=False)
        return
    with ExitStack() as held_lease:
        # A run's scan writes `postings.status` too, so the write holds T133's scan lease, as
        # `refetch --apply` does: a running scan refuses this, and a scan starting now waits.
        try:
            held_lease.enter_context(scan_lease(app_ctx.settings))
        except ScanLockHeldError as exc:
            typer.echo(f"{name} refused: {exc}")
            raise typer.Exit(code=2) from None
        ensure_schema(engine)
        # A run of its OWN: `posting_events.run_id` is NOT NULL, and borrowing another run's id
        # would make that run claim closures it never observed.
        run_id = ensure_run(engine, None)
        with write_connection(engine) as conn, conn.begin():  # T134: read-then-write
            outcome = (
                close_postings(conn, posting_ids, run_id=run_id, evidence=evidence, at=utcnow())
                if close
                else reopen_postings(conn, posting_ids, run_id=run_id)
            )
        finish_run(engine, run_id)
    _report(name, outcome, applied=True, run_id=run_id)


def _report(
    name: str, outcome: dict[int, OwnerClose], *, applied: bool, run_id: int | None = None
) -> None:
    for posting_id, result in outcome.items():
        typer.echo(f"  {posting_id}\t{result}")
    counts = {kind: sum(1 for r in outcome.values() if r is kind) for kind in OwnerClose}
    summary = ", ".join(f"{kind} {count}" for kind, count in counts.items() if count)
    where = f" under run {run_id}" if run_id is not None else ""
    verb = "applied" if applied else "would apply"
    typer.echo(f"{name}: {verb} {len(outcome)} posting(s){where}: {summary or 'nothing'}")
    if not applied and (counts[OwnerClose.CLOSED] or counts[OwnerClose.REOPENED]):
        typer.echo("  re-run with --apply to write.")
