"""T370: move superseded deterministic eligibility rows to an archive file, ids unchanged.

Every profile or rules change re-evaluates the open corpus under a new
`(profile_hash, rules_hash)` identity and keeps the old rows: the tables are append-only (D-546).
On the 2026-11-29 store the current identity held 902,465 of 6.2M inputs, and the superseded ones
sat inside the pages every pass reads. `_pending`'s anti-join probes
`ix_eligibility_inputs_version_identity` once per open posting, and an open posting's current
version carried 4.45 entries there on average, one of them current, so the cold read walked most
of a 913 MB index.

**What moves.** A superseded input moves, with its evaluations, requirements and support rows,
only when all six hold:

1. its identity is neither the current one nor one of the `keep` most recent superseded ones
   (recency is the identity's newest input id);
2. it is on an OPEN posting's CURRENT version;
3. no LLM evaluation references it (the gate's re-key recovery and the funnel read LLM rows under
   any key);
4. the current identity holds a deterministic evaluation of the same version whose id is HIGHER
   than every evaluation of it;
5. every evaluation of it names a run (the funnel counts the store's run-less evaluations);
6. every evaluation of it was written by a run older than `run_floor`, the oldest run the
   delivery-drought detector reads (`notify.delivery_drought.window_run_ids`).

Rule 4 keeps every reader's answer unchanged without teaching any reader about the archive. A
reader scoped to the current identity never reads a superseded row. `load_audit`'s fallback, the
newest evaluation of ANY identity for a posting (what `show`, the runner and the viewer get for a
closed posting), is answered by a row at least as new as that current-identity row, and that row
stays; so is the runner's newest-evaluation-per-posting read. Closed postings and older versions
keep every row, because their newest row can be a superseded one. Rules 5 and 6 cover the two
readers that count evaluations by run rather than by posting.

**How it moves: copy, then delete.** SQLite in WAL mode does not commit across attached files
atomically, so one transaction cannot both write the archive and delete from the store safely.
The copy is one transaction on the archive: the rows that are movable now, ids unchanged. The
delete is one transaction on the store, under its write lock. It re-reads the current identity
and refuses if it moved (`ArchiveIdentityChanged`: a `policy set` does not take the scan lease,
and `rules.yaml` is a file; it is read again just before the commit),
recomputes the movable rows, keeps only those already in the archive, proves each equal to its
archived copy column by column and storage class by storage class, and deletes them children
first, foreign keys on, with the four no-delete triggers dropped and re-created inside it. A row
copied by an interrupted call and no longer movable stays in both files; no step can leave a row
in neither.

**ids.** SQLite gives a new row one more than its table's largest rowid, so a moved id at or above
the largest id that stays live could be handed out again. That is refused (`ArchiveIdReuse`) in
both phases.

The archive only grows: its tables carry the same no-update and no-delete triggers, and their
columns are the store's at the first move (a later column fails the copy loudly). Nothing reads
it; open it with `ATTACH` to audit an archived identity. The store shrinks only after a VACUUM,
which this module never runs.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import Any, cast

from sqlalchemy import Engine

#: The archive, under the data dir so a copy of the data dir carries it.
ARCHIVE_RELPATH = Path("archive") / "eligibility.db"
_SCHEMA = "archive"
#: Parents first: the copy order. The delete runs in reverse, so no delete orphans a child.
TABLES = (
    "eligibility_inputs",
    "eligibility_evaluations",
    "eligibility_requirements",
    "eligibility_support",
)
#: Each child table's key into the table before it in `TABLES`.
_PARENT_KEY = {
    "eligibility_evaluations": "input_id",
    "eligibility_requirements": "evaluation_id",
    "eligibility_support": "requirement_id",
}
#: `run_floor=None` (no delivery run yet): no run is old enough to matter, so every run is.
_NO_FLOOR = 2**63 - 1
#: Posting versions `superseded_ratio` reads, spread evenly over the ids: the cost does not grow
#: with the store, and on the 2026-12-27 store it answered within 1% of the exact count.
_SAMPLE_VERSIONS = 2000

Identity = tuple[str, str]


class ArchiveIdReuse(RuntimeError):
    """A row to move has an id at or above the largest id staying live: SQLite could reuse it."""

    def __init__(self, table: str, moved_max: int, live_max: int | None) -> None:
        super().__init__(
            f"{table}: moving id {moved_max} would let SQLite hand it out again (largest id "
            f"staying live: {live_max}); nothing was moved"
        )
        self.table = table


class ArchiveMismatch(RuntimeError):
    """A live row to delete differs from its archived copy, or has none."""

    def __init__(self, table: str, row_id: object) -> None:
        super().__init__(
            f"{table}: row {row_id} differs from its archived copy; nothing was deleted"
        )
        self.table = table
        self.row_id = row_id


class ArchiveIdentityChanged(RuntimeError):
    """The current identity moved while rows were moving, so the rows to delete may be current."""

    def __init__(self, was: Identity, now: Identity | None) -> None:
        super().__init__(
            f"the current eligibility identity changed during the move ({was} -> {now}); "
            "nothing was deleted"
        )


class ArchiveTriggerMissing(RuntimeError):
    """A table this module deletes from lacks its no-delete trigger: an unexpected schema."""

    def __init__(self, name: str) -> None:
        super().__init__(f"trigger {name} is missing; refusing to delete")
        self.name = name


@dataclass(frozen=True)
class ArchivePlan:
    """The identities a move keeps and the rows it moves, per table."""

    current: Identity
    kept: tuple[Identity, ...]
    superseded: tuple[Identity, ...]
    rows: dict[str, int]


def archive_path(data_dir: Path) -> Path:
    return data_dir / ARCHIVE_RELPATH


def _driver(raw: Any) -> sqlite3.Connection:
    return cast(sqlite3.Connection, raw.driver_connection)


def _identities_newest_first(cur: sqlite3.Cursor, where: str = "") -> list[Identity]:
    return [
        (str(p), str(r))
        for p, r in cur.execute(
            f"SELECT profile_hash, rules_hash FROM main.eligibility_inputs {where} "
            "GROUP BY profile_hash, rules_hash ORDER BY max(id) DESC"
        )
    ]


def _split(
    identities: Sequence[Identity], current: Identity, keep: int
) -> tuple[tuple[Identity, ...], tuple[Identity, ...]]:
    superseded = [i for i in identities if i != current]
    return tuple(superseded[:keep]), tuple(superseded[keep:])


@dataclass(frozen=True)
class _Movable:
    """The movable-input SELECT (rules 1-6) and its parameters."""

    sql: str
    params: tuple[object, ...]


def _movable(
    current: Identity, kept: Sequence[Identity], run_floor: int | None, versions: str | None = None
) -> _Movable:
    """`versions`, a list of posting version ids in SQL, narrows the rows to those versions."""
    # `CROSS JOIN` and `+p.status` make SQLite start from the listed ids, not from every open
    # posting.
    open_versions = (
        """main.postings p
            JOIN main.posting_versions pv INDEXED BY ix_posting_versions_posting_captured
                ON pv.posting_id = p.id
            WHERE p.status = 'open'"""
        if versions is None
        else f"""main.posting_versions pv
            CROSS JOIN main.postings p ON p.id = pv.posting_id
            WHERE pv.id IN ({versions}) AND +p.status = 'open'"""
    )
    values = ", ".join("(?, ?)" for _ in range(len(kept) + 1))
    sql = f"""
        SELECT i.id FROM main.eligibility_inputs i
        WHERE i.posting_version_id IN (
            SELECT pv.id FROM {open_versions} AND NOT EXISTS (
                SELECT 1 FROM main.posting_versions n
                WHERE n.posting_id = pv.posting_id
                AND (n.captured_at, n.id) > (pv.captured_at, pv.id)))
        AND (i.profile_hash, i.rules_hash) NOT IN (VALUES {values})
        AND NOT EXISTS (
            SELECT 1 FROM main.eligibility_evaluations e
            WHERE e.input_id = i.id
            AND (e.engine_kind = 'llm' OR e.run_id IS NULL OR e.run_id >= ?))
        AND EXISTS (
            SELECT 1 FROM main.eligibility_inputs ci
            JOIN main.eligibility_evaluations ce ON ce.input_id = ci.id
            WHERE ci.posting_version_id = i.posting_version_id
            AND ci.profile_hash = ? AND ci.rules_hash = ?
            AND ce.engine_kind = 'deterministic'
            AND ce.id > (
                SELECT coalesce(max(e2.id), 0) FROM main.eligibility_evaluations e2
                WHERE e2.input_id = i.id))
    """
    flat = [h for identity in (current, *kept) for h in identity]
    floor = _NO_FLOOR if run_floor is None else run_floor
    return _Movable(sql, (*flat, floor, *current))


def plan_archive(
    engine: Engine, current: Identity, keep: int, run_floor: int | None
) -> ArchivePlan:
    """Count what `archive_superseded` would move, reading only (pass the read-only engine)."""
    raw = engine.raw_connection()
    try:
        cur = _driver(raw).cursor()
        kept, superseded = _split(_identities_newest_first(cur), current, keep)
        movable = _movable(current, kept, run_floor)
        row = cur.execute(
            f"""
            WITH mi AS ({movable.sql}),
            me AS (
                SELECT id FROM main.eligibility_evaluations
                WHERE input_id IN (SELECT id FROM mi)),
            mr AS (
                SELECT id FROM main.eligibility_requirements
                WHERE evaluation_id IN (SELECT id FROM me))
            SELECT (SELECT count(*) FROM mi), (SELECT count(*) FROM me),
                (SELECT count(*) FROM mr),
                (SELECT count(*) FROM main.eligibility_support
                 WHERE requirement_id IN (SELECT id FROM mr))
            """,
            movable.params,
        ).fetchone()
    finally:
        raw.close()
    return ArchivePlan(
        current=current,
        kept=kept,
        superseded=superseded,
        rows=dict(zip(TABLES, map(int, row), strict=True)),
    )


def superseded_ratio(
    engine: Engine, current: Identity, keep: int, run_floor: int | None
) -> float:
    """About how many times the current identity's inputs `archive_superseded` would move.

    Reads only, for `doctor` (T557). `plan_archive` counts exactly but walks the whole identity
    index; this applies the same rules to `_SAMPLE_VERSIONS` versions, evenly spaced. A store with
    fewer versions is read whole, so its answer is exact. 0.0 when the sample holds no current row.
    """
    raw = engine.raw_connection()
    try:
        cur = _driver(raw).cursor()
        top = cur.execute("SELECT max(id) FROM main.posting_versions").fetchone()[0] or 0
        ids = range(1, top + 1, max(1, top // _SAMPLE_VERSIONS))
        versions = ", ".join(map(str, ids))
        sampled = f"WHERE posting_version_id IN ({versions})"
        kept, _ = _split(_identities_newest_first(cur, sampled), current, keep)
        movable = _movable(current, kept, run_floor, versions)
        current_rows = cur.execute(
            f"SELECT count(*) FROM main.eligibility_inputs {sampled} "
            "AND profile_hash = ? AND rules_hash = ?",
            current,
        ).fetchone()[0]
        moved_rows = cur.execute(
            f"SELECT count(*) FROM ({movable.sql})", movable.params
        ).fetchone()[0]
    finally:
        raw.close()
    return moved_rows / current_rows if current_rows else 0.0


def _target(table: str) -> str:
    return f"temp.move_{table}"


def _select_targets(cur: sqlite3.Cursor, movable: _Movable, *, archived_only: bool) -> None:
    """One temp table of ids per table: the movable inputs (only those already archived when
    `archived_only`) and every live row under them."""
    for table in TABLES:
        cur.execute(f"DROP TABLE IF EXISTS {_target(table)}")
    in_archive = (
        f"WHERE id IN (SELECT id FROM {_SCHEMA}.eligibility_inputs)" if archived_only else ""
    )
    cur.execute(
        f"CREATE TEMP TABLE move_eligibility_inputs AS "
        f"SELECT id FROM ({movable.sql}) {in_archive}",
        movable.params,
    )
    for parent, child in zip(TABLES, TABLES[1:], strict=False):
        cur.execute(
            f"CREATE TEMP TABLE move_{child} AS SELECT id FROM main.{child} "
            f"WHERE {_PARENT_KEY[child]} IN (SELECT id FROM {_target(parent)})"
        )


def _ensure_archive_tables(cur: sqlite3.Cursor) -> None:
    for table in TABLES:
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS {_SCHEMA}.{table} AS SELECT * FROM main.{table} WHERE 0"
        )
        cur.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {_SCHEMA}.ux_{table}_id ON {table} (id)")
        for verb in ("UPDATE", "DELETE"):
            cur.execute(
                f"CREATE TRIGGER IF NOT EXISTS {_SCHEMA}.{table}_no_{verb.lower()} "
                f"BEFORE {verb} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
            )


def _check_id_reuse(cur: sqlite3.Cursor) -> None:
    for table in TABLES:
        moved_max = cur.execute(f"SELECT max(id) FROM {_target(table)}").fetchone()[0]
        if moved_max is None:
            continue
        live_max = cur.execute(
            f"SELECT max(id) FROM main.{table} "
            f"WHERE id NOT IN (SELECT id FROM {_target(table)})"
        ).fetchone()[0]
        if live_max is None or moved_max >= live_max:
            raise ArchiveIdReuse(table, int(moved_max), None if live_max is None else int(live_max))


def _copy(cur: sqlite3.Cursor, movable: _Movable) -> None:
    cur.execute("BEGIN")
    try:
        _ensure_archive_tables(cur)
        _select_targets(cur, movable, archived_only=False)
        _check_id_reuse(cur)
        for table in TABLES:
            cur.execute(
                f"INSERT INTO {_SCHEMA}.{table} SELECT * FROM main.{table} "
                f"WHERE id IN (SELECT id FROM {_target(table)}) "
                f"AND id NOT IN (SELECT id FROM {_SCHEMA}.{table})"
            )
    except BaseException:
        cur.execute("ROLLBACK")
        raise
    cur.execute("COMMIT")


def _typed(row: Sequence[Any] | None) -> tuple[tuple[type, Any], ...] | None:
    """A row as (storage class, value) pairs: `1 == 1.0` in Python, and a copy must keep both."""
    return None if row is None else tuple((type(v), v) for v in row)


def _verify(conn: sqlite3.Connection) -> None:
    """Prove every live row about to be deleted equal to its archived copy."""
    for table in TABLES:
        # Closed on every exit: a half-read statement keeps the archive locked, and the DETACH
        # that follows a mismatch would then raise in place of the mismatch.
        with closing(conn.cursor()) as live, closing(conn.cursor()) as moved:
            live.execute(
                f"SELECT * FROM main.{table} "
                f"WHERE id IN (SELECT id FROM {_target(table)}) ORDER BY id"
            )
            moved.execute(
                f"SELECT * FROM {_SCHEMA}.{table} "
                f"WHERE id IN (SELECT id FROM {_target(table)}) ORDER BY id"
            )
            for a, b in zip_longest(live, moved):
                if _typed(a) != _typed(b):
                    raise ArchiveMismatch(table, (a or b)[0])


def _delete(
    conn: sqlite3.Connection,
    movable: _Movable,
    current: Identity,
    identity_now: Callable[[], Identity | None],
) -> dict[str, int]:
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    try:
        # Under the write lock no other writer can commit a profile change, so a read on another
        # connection now sees the identity that holds for the rest of this transaction.
        if (now := identity_now()) != current:
            raise ArchiveIdentityChanged(current, now)
        _select_targets(cur, movable, archived_only=True)
        _verify(conn)
        _check_id_reuse(cur)
        triggers: list[str] = []
        for table in TABLES:
            name = f"{table}_no_delete"
            found = cur.execute(
                "SELECT sql FROM main.sqlite_master WHERE type = 'trigger' AND name = ?", (name,)
            ).fetchone()
            if found is None:
                raise ArchiveTriggerMissing(name)
            triggers.append(str(found[0]))
            cur.execute(f"DROP TRIGGER main.{name}")
        deleted: dict[str, int] = {}
        for table in reversed(TABLES):
            cur.execute(f"DELETE FROM main.{table} WHERE id IN (SELECT id FROM {_target(table)})")
            deleted[table] = cur.rowcount
        for sql in triggers:
            cur.execute(sql)
        # Once more just before the commit: the identity also hangs on `rules.yaml`, a file no lock
        # covers, so an edit during the verify and the deletes is caught here and rolls them back.
        if (now := identity_now()) != current:
            raise ArchiveIdentityChanged(current, now)
    except BaseException:
        cur.execute("ROLLBACK")
        raise
    cur.execute("COMMIT")
    return {table: deleted[table] for table in TABLES}


def archive_superseded(
    engine: Engine,
    data_dir: Path,
    current: Identity,
    keep: int,
    run_floor: int | None,
    identity_now: Callable[[], Identity | None],
) -> ArchivePlan:
    """Copy what `plan_archive` counts into the archive, then delete it from the store.

    `identity_now` reads the current identity on a connection of its own. `rows` in the result
    is what left the store, per table, including rows an interrupted earlier call copied. The
    caller holds the scan lease, so no run writes while rows move.
    """
    target = archive_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The DBAPI connection, not a SQLAlchemy one: `ATTACH` is refused inside a transaction, and
    # SQLAlchemy begins one on its first statement. The engine's connect hook already set WAL, the
    # busy timeout, foreign keys on and no implicit BEGIN, so each transaction here is this
    # module's own.
    raw = engine.raw_connection()
    try:
        conn = _driver(raw)
        cur = conn.cursor()
        cur.execute(f"ATTACH DATABASE ? AS {_SCHEMA}", (str(target),))
        try:
            kept, superseded = _split(_identities_newest_first(cur), current, keep)
            movable = _movable(current, kept, run_floor)
            _copy(cur, movable)
            moved = _delete(conn, movable, current, identity_now)
            return ArchivePlan(current=current, kept=kept, superseded=superseded, rows=moved)
        finally:
            for table in TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {_target(table)}")
            cur.execute(f"DETACH DATABASE {_SCHEMA}")
    finally:
        raw.close()
