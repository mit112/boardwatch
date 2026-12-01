"""`boardwatch arming` (T340 slice 5): the arming report over a real store."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from sqlalchemy import insert, update
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.queries import insert_run
from boardwatch.store.tables import board_scans, companies, runs


def _cli(data_dir: Path, args: list[str]):
    return CliRunner().invoke(app, ["--data-dir", str(data_dir), *args])


def test_the_report_names_every_head_scan_provider(tmp_path: Path) -> None:
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    yesterday = utcnow() - timedelta(days=1)
    with engine.begin() as conn:
        wd = [int(conn.execute(insert(companies).values(
            name=s, provider="workday", slug=s, source="user", watched=True,
        )).inserted_primary_key[0]) for s in ("a", "b")]
    run = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run).values(
            started_at=yesterday, finished_at=yesterday,
        ))
        for company, pages in zip(wd, (30, 10), strict=True):
            conn.execute(insert(board_scans).values(
                run_id=run, company_id=company, started_at=yesterday, finished_at=yesterday,
                status="complete", postings_listed=0, pipeline_scan=True, listing_pages=pages,
            ))

    result = _cli(tmp_path, ["arming", "--json"])
    assert result.exit_code == 0, result.output
    report = {p["provider"]: p for p in json.loads(result.stdout)["providers"]}
    assert sorted(report) == ["oraclehcm", "smartrecruiters", "workday"]
    workday = report["workday"]
    assert workday["configured"] is False and workday["closures"]["armed"] is None
    assert (workday["stagger"]["boards"], workday["stagger"]["pages"]) == (2, 40)
    assert [(n["night"], n["boards"], n["full"], n["listing_pages"]) for n in workday["nights"]] == [
        (yesterday.date().isoformat(), 2, 2, 40),
    ]

    text = _cli(tmp_path, ["arming"])
    assert text.exit_code == 0, text.output
    assert "workday: not armed (not in head_scan_providers)" in text.stdout
    assert "2 boards, 40 pages over 7 nights" in text.stdout


def test_an_absent_store_is_refused_and_not_created(tmp_path: Path) -> None:
    """Codex round 1: the writable engine created `boardwatch.db` before reporting it absent."""
    result = _cli(tmp_path, ["arming"])
    assert result.exit_code == 1
    assert "schema: ABSENT" in result.output
    assert not (tmp_path / "boardwatch.db").exists()
