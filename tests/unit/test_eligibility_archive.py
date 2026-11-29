"""T370: superseded deterministic eligibility rows move to the archive, and no reader's answer moves.

One store holds every case the four rules separate. Identities, oldest first: A, B, C (superseded) and
CUR (current). With `keep=1`, C is kept live.

| posting | versions | rows | expected |
|---|---|---|---|
| open1 | v1 | A, B, C, CUR | A and B move; C kept; CUR current |
| closed | v2 | A, CUR | stay (rule 2: closed) |
| open3 | v3old, v3new | A, CUR on each | A on v3new moves; A on v3old stays (rule 2: not current) |
| open4 | v4 | A | stays (rule 4: CUR has not evaluated it) |
| open5 | v5 | A det + llm on A's input, CUR | stays (rule 3: an LLM row references it) |
| open6 | v6 | A, CUR, then A again at a later engine version | stays (rule 4: A's newest is after CUR's) |
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert, text
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.eligibility.audit import load_audit
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import current_evaluations, engine_version
from boardwatch.scan.coordinator import scan_lease
from boardwatch.store import eligibility_archive as ea
from boardwatch.store.db import ensure_schema, get_engine, get_readonly_engine
from boardwatch.store.eligibility import RequirementItem, SupportItem, record_evaluation
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import companies, jobs, posting_versions

A, B, C, CUR = (("pf", "rA"), ("pf", "rB"), ("pf", "rC"), ("pf", "rCUR"))
TABLES = ea.TABLES


def _reqs() -> list[RequirementItem]:
    return [
        RequirementItem(
            requiredness="required", requirement_text="5+ years Python",
            jd_locator={"span": [0, 5]}, disposition="met", rule_id="py:years",
            support=[
                SupportItem(profile_locator={"s": 1}, evidence_quote="Python", support_kind="explicit"),
                SupportItem(profile_locator={"s": 2}, evidence_quote="8 yrs", support_kind="corroborating"),
            ],
        ),
        RequirementItem(
            requiredness="preferred", requirement_text="US work authorization",
            jd_locator={"span": [6, 9]}, disposition="unknown",
        ),
    ]


class Store:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.t0 = utcnow()
        with engine.begin() as conn:
            self.cid = int(conn.execute(insert(companies).values(
                name="Acme", provider="greenhouse", slug="acme", source="user", watched=True,
            )).inserted_primary_key[0])

    def posting(self, ppid: str, *, status: str = "open") -> int:
        with self.engine.begin() as conn:
            jid = int(conn.execute(insert(jobs).values(created_at=self.t0)).inserted_primary_key[0])
            return insert_posting(
                conn, company_id=self.cid, job_id=jid, provider_posting_id=ppid, title="Eng",
                normalized_title="eng", first_seen_at=self.t0, last_seen_at=self.t0, status=status,
                consecutive_missing=0, content_hash=ppid, body_text="body",
            )

    def version(self, posting_id: int, minute: int) -> int:
        with self.engine.begin() as conn:
            return int(conn.execute(insert(posting_versions).values(
                posting_id=posting_id, content_hash=f"h{posting_id}-{minute}", body_text="body",
                captured_at=self.t0 + timedelta(minutes=minute), run_id=None, capture_reason="new",
            )).inserted_primary_key[0])

    def evaluate(
        self, version_id: int, ident: tuple[str, str], *, kind: str = "deterministic",
        engine: str | None = None, verdict: str = "eligible",
    ) -> int:
        with self.engine.begin() as conn:
            return record_evaluation(
                conn, posting_version_id=version_id, profile_hash=ident[0],
                profile_snapshot={"p": ident[0]}, rules_hash=ident[1], rules_snapshot={"r": ident[1]},
                input_fingerprint=f"{version_id}:{ident[0]}:{ident[1]}", engine_kind=kind,
                engine_version=engine or engine_version(), verdict=verdict, score=None,
                requirements=_reqs(),
                idempotency_key=f"llm-{version_id}-{ident[1]}" if kind == "llm" else None,
            )


def _dump(engine: Engine) -> dict[str, dict[int, tuple[Any, ...]]]:
    with engine.connect() as conn:
        return {
            t: {int(r[0]): tuple(r) for r in conn.execute(text(f"SELECT * FROM {t}"))} for t in TABLES
        }


def _archive_dump(data_dir: Path) -> dict[str, dict[int, tuple[Any, ...]]]:
    path = ea.archive_path(data_dir)
    if not path.exists():
        return {t: {} for t in TABLES}
    with sqlite3.connect(path) as conn:
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {
            t: {int(r[0]): tuple(r) for r in conn.execute(f"SELECT * FROM {t}")} if t in present else {}
            for t in TABLES
        }


def _crash(*_: Any) -> dict[str, int]:
    raise KeyboardInterrupt


@pytest.fixture()
def built(tmp_path: Path) -> dict[str, Any]:
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    s = Store(engine)
    open1, closed, open3, open4, open5, open6 = (
        s.posting("open1"), s.posting("closed", status="closed"), s.posting("open3"),
        s.posting("open4"), s.posting("open5"), s.posting("open6"),
    )
    v1, v2, v3old, v4, v5, v6 = (
        s.version(open1, 0), s.version(closed, 0), s.version(open3, 0), s.version(open4, 0),
        s.version(open5, 0), s.version(open6, 0),
    )
    v3new = s.version(open3, 10)
    # Identity A's rows first, then B, C, CUR, so recency by newest input id is A < B < C < CUR.
    moved_evals = [s.evaluate(v1, A)]
    s.evaluate(v2, A)
    s.evaluate(v3old, A)
    moved_evals.append(s.evaluate(v3new, A))
    s.evaluate(v4, A)
    s.evaluate(v5, A)
    s.evaluate(v5, A, kind="llm")
    s.evaluate(v6, A)
    moved_evals.append(s.evaluate(v1, B))
    s.evaluate(v1, C)
    for version_id in (v1, v2, v3old, v3new, v5, v6):
        s.evaluate(version_id, CUR)
    s.evaluate(v6, A, engine="later")  # A's input on v6 gains an evaluation newer than CUR's
    return {
        "engine": engine, "data_dir": tmp_path, "postings": (open1, closed, open3, open4, open5, open6),
        "open_versions": (v1, v3new, v4, v5, v6), "moved_evals": moved_evals,
    }


def _expected_moved(engine: Engine, eval_ids: list[int]) -> dict[str, set[int]]:
    with engine.connect() as conn:
        def ids(sql: str, keys: set[int]) -> set[int]:
            if not keys:
                return set()
            marks = ",".join(str(k) for k in sorted(keys))
            return {int(r[0]) for r in conn.execute(text(sql.format(marks)))}

        evals = set(eval_ids)
        inputs = ids("SELECT input_id FROM eligibility_evaluations WHERE id IN ({})", evals)
        reqs = ids("SELECT id FROM eligibility_requirements WHERE evaluation_id IN ({})", evals)
        support = ids("SELECT id FROM eligibility_support WHERE requirement_id IN ({})", reqs)
    return {
        "eligibility_inputs": inputs, "eligibility_evaluations": evals,
        "eligibility_requirements": reqs, "eligibility_support": support,
    }


def _audits(engine: Engine, posting_ids: tuple[int, ...]) -> list[Any]:
    catalog = load_rules(Path("/nonexistent"))
    with engine.connect() as conn:
        return [
            view
            for pid in posting_ids
            for view in (
                load_audit(conn, pid, catalog),
                load_audit(conn, pid, catalog, profile_hash=CUR[0], rules_hash=CUR[1]),
            )
        ]


def test_plan_counts_exactly_the_movable_rows_and_writes_nothing(built):
    expected = _expected_moved(built["engine"], built["moved_evals"])
    before = _dump(built["engine"])
    plan = ea.plan_archive(get_readonly_engine(built["data_dir"]), CUR, keep=1)
    assert plan.kept == (C,)
    assert plan.superseded == (B, A)
    assert plan.rows == {t: len(expected[t]) for t in TABLES}
    assert plan.rows["eligibility_inputs"] == 3
    assert _dump(built["engine"]) == before
    assert not ea.archive_path(built["data_dir"]).exists()


def test_apply_moves_exactly_the_planned_rows_byte_for_byte(built):
    engine, data_dir = built["engine"], built["data_dir"]
    expected = _expected_moved(engine, built["moved_evals"])
    before = _dump(engine)
    plan = ea.archive_superseded(engine, data_dir, CUR, keep=1)
    after, archived = _dump(engine), _archive_dump(data_dir)
    assert plan.rows == {t: len(expected[t]) for t in TABLES}
    for table in TABLES:
        assert set(archived[table]) == expected[table]
        assert archived[table] == {i: before[table][i] for i in expected[table]}
        assert after[table] == {i: r for i, r in before[table].items() if i not in expected[table]}


def test_no_reader_answer_changes(built):
    engine, data_dir = built["engine"], built["data_dir"]
    audits = _audits(engine, built["postings"])
    with engine.connect() as conn:
        evals = current_evaluations(conn, list(built["open_versions"]), *CUR)
    llm = _dump(engine)["eligibility_evaluations"]
    llm_rows = {i: r for i, r in llm.items() if r[2] == "llm"}
    ea.archive_superseded(engine, data_dir, CUR, keep=1)
    assert _audits(engine, built["postings"]) == audits
    with engine.connect() as conn:
        assert current_evaluations(conn, list(built["open_versions"]), *CUR) == evals
    after = _dump(engine)["eligibility_evaluations"]
    assert {i: r for i, r in after.items() if r[2] == "llm"} == llm_rows


def test_keep_zero_moves_the_newest_superseded_identity_too(built):
    plan = ea.plan_archive(get_readonly_engine(built["data_dir"]), CUR, keep=0)
    assert plan.kept == ()
    assert plan.rows["eligibility_inputs"] == 4  # A on v1 and v3new, B and C on v1


def test_a_second_call_moves_nothing_and_triggers_still_guard_both_files(built):
    engine, data_dir = built["engine"], built["data_dir"]
    ea.archive_superseded(engine, data_dir, CUR, keep=1)
    archived = _archive_dump(data_dir)
    again = ea.archive_superseded(engine, data_dir, CUR, keep=1)
    assert again.rows == {t: 0 for t in TABLES}
    assert _archive_dump(data_dir) == archived
    with engine.begin() as conn:
        for table in TABLES:
            with pytest.raises(Exception, match="append-only"):
                conn.execute(text(f"DELETE FROM {table}"))
    with sqlite3.connect(ea.archive_path(data_dir)) as conn:
        for table in TABLES:
            for stmt in (f"DELETE FROM {table}", f"UPDATE {table} SET id = id"):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    conn.execute(stmt)


def test_an_interrupted_move_is_finished_by_the_next_call(built, monkeypatch):
    engine, data_dir = built["engine"], built["data_dir"]
    expected = _expected_moved(engine, built["moved_evals"])
    before = _dump(engine)
    monkeypatch.setattr(ea, "_delete", _crash)
    with pytest.raises(KeyboardInterrupt):
        ea.archive_superseded(engine, data_dir, CUR, keep=1)
    assert _dump(engine) == before  # copied, nothing deleted
    assert {t: set(rows) for t, rows in _archive_dump(data_dir).items()} == expected
    monkeypatch.undo()
    plan = ea.archive_superseded(engine, data_dir, CUR, keep=1)
    assert plan.rows == {t: len(expected[t]) for t in TABLES}
    after = _dump(engine)
    for table in TABLES:
        assert after[table] == {i: r for i, r in before[table].items() if i not in expected[table]}


def test_a_copy_that_differs_from_its_original_deletes_nothing(built, monkeypatch):
    engine, data_dir = built["engine"], built["data_dir"]
    monkeypatch.setattr(ea, "_delete", _crash)
    with pytest.raises(KeyboardInterrupt):
        ea.archive_superseded(engine, data_dir, CUR, keep=1)
    monkeypatch.undo()
    with sqlite3.connect(ea.archive_path(data_dir)) as conn:
        conn.execute("DROP TRIGGER eligibility_requirements_no_update")
        conn.execute("UPDATE eligibility_requirements SET rationale = 'tampered' WHERE rowid = 1")
    before = _dump(engine)
    with pytest.raises(ea.ArchiveMismatch, match="eligibility_requirements"):
        ea.archive_superseded(engine, data_dir, CUR, keep=1)
    assert _dump(engine) == before


def test_moving_the_largest_id_of_a_table_is_refused(tmp_path):
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    s = Store(engine)
    version_id = s.version(s.posting("only"), 0)
    s.evaluate(version_id, A)
    with engine.begin() as conn:  # CUR's evaluation carries no requirements, so A's are the newest
        record_evaluation(
            conn, posting_version_id=version_id, profile_hash=CUR[0], profile_snapshot={},
            rules_hash=CUR[1], rules_snapshot={}, input_fingerprint="cur", engine_kind="deterministic",
            engine_version=engine_version(), verdict="eligible", score=None, requirements=[],
        )
    before = _dump(engine)
    with pytest.raises(ea.ArchiveIdReuse, match="eligibility_requirements"):
        ea.archive_superseded(engine, tmp_path, CUR, keep=0)
    assert _dump(engine) == before
    assert _archive_dump(tmp_path) == {t: {} for t in TABLES}


@pytest.fixture()
def cli_env(built, tmp_path, monkeypatch) -> dict[str, Any]:
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    return built


def _profile_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import boardwatch.cli.eligibility_cmd as cmd

    monkeypatch.setattr(cmd, "current_identity", lambda conn, settings: CUR)


def test_cli_counts_without_writing_and_moves_under_apply(cli_env, monkeypatch):
    _profile_identity(monkeypatch)
    data_dir = cli_env["data_dir"]
    before = _dump(cli_env["engine"])
    runner = CliRunner()
    counted = runner.invoke(app, ["--data-dir", str(data_dir), "eligibility", "archive", "--keep", "1"])
    assert counted.exit_code == 0, counted.output
    assert "would move: inputs 3" in counted.output
    assert _dump(cli_env["engine"]) == before
    assert not ea.archive_path(data_dir).exists()
    moved = runner.invoke(
        app, ["--data-dir", str(data_dir), "eligibility", "archive", "--keep", "1", "--apply"]
    )
    assert moved.exit_code == 0, moved.output
    assert "moved: inputs 3" in moved.output
    assert len(_archive_dump(data_dir)["eligibility_inputs"]) == 3


def test_cli_apply_refuses_while_a_run_holds_the_scan_lease(cli_env, monkeypatch):
    _profile_identity(monkeypatch)
    data_dir = cli_env["data_dir"]
    before = _dump(cli_env["engine"])
    with scan_lease(load_settings(data_dir=data_dir)):
        result = CliRunner().invoke(
            app, ["--data-dir", str(data_dir), "eligibility", "archive", "--apply"]
        )
    assert result.exit_code == 2, result.output
    assert "archive refused" in result.output
    assert _dump(cli_env["engine"]) == before
