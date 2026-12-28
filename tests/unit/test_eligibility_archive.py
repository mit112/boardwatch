"""T370: superseded deterministic eligibility rows move to the archive, and no reader's answer moves.

One store holds every case the six rules separate. Identities, oldest first: A, X (another
profile under CUR's rules hash), B, C (superseded) and CUR (current). With `keep=1`, C is kept live.
Every evaluation is written by run `old` unless the table says otherwise.

| posting | versions | rows | expected |
|---|---|---|---|
| open1 | v1 | A, B, C, CUR | A and B move; C kept; CUR current |
| closed | v2 | A, CUR | stay (rule 2: closed) |
| open3 | v3old, v3new | A, CUR on each | A on v3new moves; A on v3old stays (rule 2: not current) |
| open4 | v4 | A | stays (rule 4: CUR has not evaluated it) |
| open5 | v5 | A det + llm on A's input, CUR | stays (rule 3: an LLM row references it) |
| open6 | v6 | A, CUR, then A again at a later engine version | stays (rule 4: A's newest is after CUR's) |
| open7 | v7 | A, then X (same rules hash as CUR, other profile) | stays (rule 4: X is not CUR) |
| open8 | v8 | A, then CUR as an LLM row only | stays (rule 4: no deterministic CUR row) |
| open9 | v9 | A with no run, CUR | stays (rule 5: a run-less evaluation) |
| open10 | v10 | A by run `recent`, CUR | moves, but stays at `run_floor=recent` (rule 6) |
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
from boardwatch.store.queries import ensure_run
from boardwatch.store.tables import companies, jobs, posting_versions

A, X, B, C, CUR = (("pf", "rA"), ("pfX", "rCUR"), ("pf", "rB"), ("pf", "rC"), ("pf", "rCUR"))
TABLES = ea.TABLES
NO_RUN = 0  # `Store.evaluate(run=NO_RUN)` writes a run-less row, as rows before run attribution are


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
        self.run = ensure_run(engine, None)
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
        engine: str | None = None, run: int | None = None,
    ) -> int:
        with self.engine.begin() as conn:
            return record_evaluation(
                conn, posting_version_id=version_id, profile_hash=ident[0],
                profile_snapshot={"p": ident[0]}, rules_hash=ident[1], rules_snapshot={"r": ident[1]},
                input_fingerprint=f"{version_id}:{ident[0]}:{ident[1]}", engine_kind=kind,
                engine_version=engine or engine_version(), verdict="eligible", score=None,
                requirements=_reqs(),
                idempotency_key=f"llm-{version_id}-{ident[0]}-{ident[1]}" if kind == "llm" else None,
                run_id=self.run if run is None else (None if run == NO_RUN else run),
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


def _cur() -> tuple[str, str]:
    return CUR


def _plan(built: dict[str, Any], keep: int = 1, floor: int | None = None) -> ea.ArchivePlan:
    return ea.plan_archive(get_readonly_engine(built["data_dir"]), CUR, keep, floor)


def _move(built: dict[str, Any], keep: int = 1, floor: int | None = None) -> ea.ArchivePlan:
    return ea.archive_superseded(built["engine"], built["data_dir"], CUR, keep, floor, _cur)


@pytest.fixture()
def built(tmp_path: Path) -> dict[str, Any]:
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    s = Store(engine)
    p = {name: s.posting(name) for name in (
        "open1", "open3", "open4", "open5", "open6", "open7", "open8", "open9", "open10")}
    p["closed"] = s.posting("closed", status="closed")
    v = {name: s.version(pid, 0) for name, pid in p.items()}
    v3new = s.version(p["open3"], 10)
    recent = ensure_run(engine, None)
    # A's rows first, then X, B, C, CUR, so recency by newest input id is A < X < B < C < CUR.
    moved_evals = [s.evaluate(v["open1"], A), s.evaluate(v3new, A)]
    for name in ("closed", "open3", "open4", "open5", "open6", "open7", "open8"):
        s.evaluate(v[name], A)
    s.evaluate(v["open5"], A, kind="llm")
    s.evaluate(v["open9"], A, run=NO_RUN)
    recent_eval = s.evaluate(v["open10"], A, run=recent)
    s.evaluate(v["open7"], X)
    moved_evals.append(s.evaluate(v["open1"], B))
    s.evaluate(v["open1"], C)
    for name in ("open1", "closed", "open3", "open5", "open6", "open9", "open10"):
        s.evaluate(v[name], CUR)
    s.evaluate(v3new, CUR)
    s.evaluate(v["open8"], CUR, kind="llm")
    s.evaluate(v["open6"], A, engine="later")  # A's input on v6 gains an evaluation newer than CUR's
    return {
        "engine": engine, "data_dir": tmp_path, "store": s, "postings": tuple(p.values()),
        "open_versions": tuple(vid for name, vid in v.items() if name != "closed") + (v3new,),
        "moved_evals": moved_evals, "recent": recent, "recent_eval": recent_eval, "v": v,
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


def _assert_moved_exactly(
    built: dict[str, Any], before: dict[str, Any], expected: dict[str, set[int]]
) -> None:
    after, archived = _dump(built["engine"]), _archive_dump(built["data_dir"])
    for table in TABLES:
        assert archived[table] == {i: before[table][i] for i in expected[table]}, table
        assert after[table] == {
            i: r for i, r in before[table].items() if i not in expected[table]
        }, table


def test_plan_counts_exactly_the_movable_rows_and_writes_nothing(built):
    expected = _expected_moved(built["engine"], built["moved_evals"] + [built["recent_eval"]])
    before = _dump(built["engine"])
    plan = _plan(built)
    assert plan.kept == (C,)
    assert plan.superseded == (B, X, A)
    assert plan.rows == {t: len(expected[t]) for t in TABLES}
    assert plan.rows["eligibility_inputs"] == 4
    assert _dump(built["engine"]) == before
    assert not ea.archive_path(built["data_dir"]).exists()


def test_apply_moves_exactly_the_planned_rows_byte_for_byte(built):
    expected = _expected_moved(built["engine"], built["moved_evals"] + [built["recent_eval"]])
    before = _dump(built["engine"])
    plan = _move(built)
    assert plan.rows == {t: len(expected[t]) for t in TABLES}
    _assert_moved_exactly(built, before, expected)


def test_a_run_inside_the_drought_window_keeps_its_rows(built):
    expected = _expected_moved(built["engine"], built["moved_evals"])
    before = _dump(built["engine"])
    assert _plan(built, floor=built["recent"]).rows["eligibility_inputs"] == 3
    _move(built, floor=built["recent"])
    _assert_moved_exactly(built, before, expected)


def test_no_reader_answer_changes(built):
    engine = built["engine"]
    audits = _audits(engine, built["postings"])
    with engine.connect() as conn:
        evals = current_evaluations(conn, list(built["open_versions"]), *CUR)
        unattributed = conn.execute(
            text("SELECT count(*) FROM eligibility_evaluations WHERE run_id IS NULL")
        ).scalar_one()
    llm = {i: r for i, r in _dump(engine)["eligibility_evaluations"].items() if r[2] == "llm"}
    _move(built)
    assert _audits(engine, built["postings"]) == audits
    with engine.connect() as conn:
        assert current_evaluations(conn, list(built["open_versions"]), *CUR) == evals
        assert conn.execute(
            text("SELECT count(*) FROM eligibility_evaluations WHERE run_id IS NULL")
        ).scalar_one() == unattributed
    after = _dump(engine)["eligibility_evaluations"]
    assert {i: r for i, r in after.items() if r[2] == "llm"} == llm


def test_keep_zero_moves_the_newest_superseded_identity_too(built):
    plan = _plan(built, keep=0)
    assert plan.kept == ()
    assert plan.rows["eligibility_inputs"] == 5  # A on v1, v3new and v10, B and C on v1


def test_a_second_call_moves_nothing_and_triggers_still_guard_both_files(built):
    engine, data_dir = built["engine"], built["data_dir"]
    _move(built)
    archived = _archive_dump(data_dir)
    assert _move(built).rows == {t: 0 for t in TABLES}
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
    expected = _expected_moved(built["engine"], built["moved_evals"] + [built["recent_eval"]])
    before = _dump(built["engine"])
    monkeypatch.setattr(ea, "_delete", _crash)
    with pytest.raises(KeyboardInterrupt):
        _move(built)
    assert _dump(built["engine"]) == before  # copied, nothing deleted
    assert {t: set(rows) for t, rows in _archive_dump(built["data_dir"]).items()} == expected
    monkeypatch.undo()
    assert _move(built).rows == {t: len(expected[t]) for t in TABLES}
    _assert_moved_exactly(built, before, expected)


def test_an_llm_row_added_after_an_interrupted_copy_keeps_its_input_live(built, monkeypatch):
    s, v = built["store"], built["v"]
    monkeypatch.setattr(ea, "_delete", _crash)
    with pytest.raises(KeyboardInterrupt):
        _move(built)
    monkeypatch.undo()
    s.evaluate(v["open1"], A, kind="llm")  # a stale gate apply lands on A's archived input
    before = _dump(built["engine"])
    expected = _expected_moved(built["engine"], built["moved_evals"][1:] + [built["recent_eval"]])
    _move(built)
    after = _dump(built["engine"])
    for table in TABLES:
        assert after[table] == {i: r for i, r in before[table].items() if i not in expected[table]}


def test_an_identity_change_during_the_move_deletes_nothing(built):
    before = _dump(built["engine"])
    with pytest.raises(ea.ArchiveIdentityChanged):
        ea.archive_superseded(built["engine"], built["data_dir"], CUR, 1, None, lambda: A)
    assert _dump(built["engine"]) == before


def test_an_identity_change_after_the_deletes_rolls_them_back(built):
    """`rules.yaml` is a file no lock covers: an edit during the verify and deletes is caught at
    the commit, and the rollback restores the rows and the no-delete triggers with them."""
    before = _dump(built["engine"])
    answers = iter([CUR, A])
    with pytest.raises(ea.ArchiveIdentityChanged):
        ea.archive_superseded(built["engine"], built["data_dir"], CUR, 1, None, lambda: next(answers))
    assert _dump(built["engine"]) == before
    with built["engine"].begin() as conn:
        with pytest.raises(Exception, match="append-only"):
            conn.execute(text("DELETE FROM eligibility_inputs"))


def test_a_copy_that_differs_from_its_original_deletes_nothing(built, monkeypatch):
    monkeypatch.setattr(ea, "_delete", _crash)
    with pytest.raises(KeyboardInterrupt):
        _move(built)
    monkeypatch.undo()
    with sqlite3.connect(ea.archive_path(built["data_dir"])) as conn:
        conn.execute("DROP TRIGGER eligibility_requirements_no_update")
        conn.execute("UPDATE eligibility_requirements SET rationale = 'tampered' WHERE rowid = 1")
    before = _dump(built["engine"])
    with pytest.raises(ea.ArchiveMismatch, match="eligibility_requirements"):
        _move(built)
    assert _dump(built["engine"]) == before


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
            run_id=s.run,
        )
    before = _dump(engine)
    with pytest.raises(ea.ArchiveIdReuse, match="eligibility_requirements"):
        ea.archive_superseded(engine, tmp_path, CUR, 0, None, _cur)
    assert _dump(engine) == before
    assert _archive_dump(tmp_path) == {t: {} for t in TABLES}


@pytest.fixture()
def cli_env(built, tmp_path, monkeypatch) -> dict[str, Any]:
    import boardwatch.cli.eligibility_cmd as cmd

    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    monkeypatch.setattr(cmd, "current_identity", lambda conn, settings: CUR)
    return built


def test_cli_counts_without_writing_and_moves_under_apply(cli_env):
    data_dir = cli_env["data_dir"]
    before = _dump(cli_env["engine"])
    runner = CliRunner()
    counted = runner.invoke(
        app, ["--data-dir", str(data_dir), "eligibility", "archive", "--keep", "1"]
    )
    assert counted.exit_code == 0, counted.output
    assert "would move: inputs 4" in counted.output
    assert _dump(cli_env["engine"]) == before
    assert not ea.archive_path(data_dir).exists()
    moved = runner.invoke(
        app, ["--data-dir", str(data_dir), "eligibility", "archive", "--keep", "1", "--apply"]
    )
    assert moved.exit_code == 0, moved.output
    assert "moved: inputs 4" in moved.output
    assert len(_archive_dump(data_dir)["eligibility_inputs"]) == 4


def test_cli_counting_a_missing_store_creates_nothing(cli_env, tmp_path):
    missing = tmp_path / "nowhere"
    result = CliRunner().invoke(app, ["--data-dir", str(missing), "eligibility", "archive"])
    assert result.exit_code == 1, result.output
    assert not missing.exists()


def test_cli_apply_refuses_while_a_run_holds_the_scan_lease(cli_env):
    data_dir = cli_env["data_dir"]
    before = _dump(cli_env["engine"])
    with scan_lease(load_settings(data_dir=data_dir)):
        result = CliRunner().invoke(
            app, ["--data-dir", str(data_dir), "eligibility", "archive", "--apply"]
        )
    assert result.exit_code == 2, result.output
    assert "archive refused" in result.output
    assert _dump(cli_env["engine"]) == before


def _pile(tmp_path: Path, extra: int) -> tuple[Engine, tuple[int, ...]]:
    """Ten open postings, each with four old identities, two recent ones and the current one, so
    `--keep 2` would move 40 inputs to 10 current; `extra` postings carry a fifth old identity."""
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    s = Store(engine)
    postings = tuple(s.posting(f"p{n}") for n in range(10))
    versions = [s.version(pid, 0) for pid in postings]
    for version in versions[:extra]:
        s.evaluate(version, X)
    for ident in [("pf", f"old{n}") for n in range(4)] + [B, C, CUR]:
        for version in versions:
            s.evaluate(version, ident)
    return engine, postings


@pytest.mark.parametrize(("extra", "due"), [(0, False), (1, True)])
def test_doctor_says_an_archive_is_due_above_four_times_the_current_rows(
    tmp_path, monkeypatch, extra, due
):
    import boardwatch.cli.doctor_cmd as doctor_cmd

    engine, _ = _pile(tmp_path, extra)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(doctor_cmd, "current_identity", lambda conn, settings: CUR)
    before = _dump(engine)
    result = CliRunner().invoke(app, ["--data-dir", str(tmp_path), "doctor", "--offline"])
    output = " ".join(result.output.split())
    assert "archive check failed" not in output, output
    assert ("An eligibility archive is due" in output) is due, output
    assert ("boardwatch eligibility archive --keep 2 --apply" in output) is due, output
    assert _dump(engine) == before


def test_the_sampled_ratio_is_close_to_the_exact_one_on_a_store_read_in_part(tmp_path, monkeypatch):
    engine, _ = _pile(tmp_path, 0)
    monkeypatch.setattr(ea, "_SAMPLE_VERSIONS", 5)  # every second version
    reader = get_readonly_engine(tmp_path)
    assert ea.superseded_ratio(reader, CUR, 2, None) == 4.0
