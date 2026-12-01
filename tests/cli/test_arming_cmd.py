"""`boardwatch arming` (T340 slice 5): the arming report over a real store."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import insert, update
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.cli.arming_cmd import _fleet_line
from boardwatch.core.clock import utcnow
from boardwatch.reports.arming import FunnelNight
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


def test_the_fleet_nights_come_from_each_nightlys_funnel_artifact(tmp_path: Path) -> None:
    """Slice 5b: the scan stage's seconds and the liveness stage's dead slots, read from the run's
    `funnel-<id>.json` under `--out-root`; with no artifact the night says 0 read and None, never
    0 seconds or 0 dead."""
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    yesterday = utcnow() - timedelta(days=1)
    with engine.begin() as conn:
        wd = int(conn.execute(insert(companies).values(
            name="a", provider="workday", slug="a", source="user", watched=True,
        )).inserted_primary_key[0])
    run = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run).values(
            started_at=yesterday, finished_at=yesterday,
        ))
        conn.execute(insert(board_scans).values(
            run_id=run, company_id=wd, started_at=yesterday, finished_at=yesterday,
            status="complete", postings_listed=0, pipeline_scan=True,
        ))
    out = tmp_path / "apps"
    (out / yesterday.date().isoformat()).mkdir(parents=True)
    (out / yesterday.date().isoformat() / f"funnel-{run}.json").write_text(json.dumps({
        "stage_durations": [{"name": "scan", "seconds": 2151.6}],
        "liveness": {"instrumented": True, "checked": 199, "dead": 51},
    }))
    night = yesterday.date().isoformat()

    found = _cli(tmp_path, ["arming", "--json", "--out-root", str(out)])
    assert found.exit_code == 0, found.output
    payload = json.loads(found.stdout)
    assert payload["fleet"] == [{
        "night": night, "runs": [run], "artifacts": 1, "scan_seconds": 2151.6,
        "liveness_checked": 199, "liveness_dead": 51, "liveness_runs": 1,
    }]
    workday = {p["provider"]: p for p in payload["providers"]}["workday"]
    # Not armed: the last baseline week ends at the latest night and holds its one reading.
    assert workday["liveness_dead"]["baseline"][-1]["dead"] == 51
    assert workday["liveness_dead"]["baseline"][-1]["nights"] == 1
    text = _cli(tmp_path, ["arming", "--out-root", str(out)])
    assert f"{night}    1       1   2,152               199             51" in text.stdout

    absent = {
        "night": night, "runs": [run], "artifacts": 0, "scan_seconds": None,
        "liveness_checked": None, "liveness_dead": None, "liveness_runs": 0,
    }
    missing = _cli(tmp_path, ["arming", "--json", "--out-root", str(tmp_path / "none")])
    assert json.loads(missing.stdout)["fleet"] == [absent]
    corrupt = tmp_path / "corrupt"
    (corrupt / night).mkdir(parents=True)
    (corrupt / night / f"funnel-{run}.json").write_text("{not json")
    unreadable = _cli(tmp_path, ["arming", "--json", "--out-root", str(corrupt)])
    assert unreadable.exit_code == 0, unreadable.output
    assert json.loads(unreadable.stdout)["fleet"] == [absent]


def test_every_provider_reads_the_weeks_ending_at_the_latest_nightly(tmp_path: Path) -> None:
    """Codex rounds 1-2: Workday's latest nightly row is two days ago, and yesterday's nightly
    scanned only Greenhouse, no head-scan provider. Workday's closure weeks and the dead-slot weeks
    both end yesterday, the latest nightly of any provider."""
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    now = utcnow()
    for provider, ago in (("workday", 2), ("greenhouse", 1)):
        at = now - timedelta(days=ago)
        with engine.begin() as conn:
            company = int(conn.execute(insert(companies).values(
                name=provider, provider=provider, slug=provider, source="user", watched=True,
            )).inserted_primary_key[0])
        run = insert_run(engine)
        with engine.begin() as conn:
            conn.execute(update(runs).where(runs.c.id == run).values(
                started_at=at, finished_at=at,
            ))
            conn.execute(insert(board_scans).values(
                run_id=run, company_id=company, started_at=at, finished_at=at,
                status="complete", postings_listed=0, pipeline_scan=True,
            ))
    result = _cli(tmp_path, ["arming", "--json", "--out-root", str(tmp_path / "none")])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    workday = {p["provider"]: p for p in payload["providers"]}["workday"]
    # The fleet holds the Greenhouse-only nightly too, not only the head-scan providers' nights.
    assert [n["night"] for n in payload["fleet"]] == [
        (now - timedelta(days=2)).date().isoformat(), (now - timedelta(days=1)).date().isoformat(),
    ]
    last_week_first = ((now - timedelta(days=1)).date() - timedelta(days=6)).isoformat()
    assert workday["closures"]["baseline"][-1]["first"] == last_week_first
    assert workday["liveness_dead"]["baseline"][-1]["first"] == last_week_first


def test_a_night_with_a_run_missing_its_liveness_prints_partial() -> None:
    """Codex verification round: two runs, one carrying liveness. The night's row must not print
    the one run's dead count as the night's."""
    night = FunnelNight(night=date(2026, 11, 29), runs=(1, 2), artifacts=2, scan_seconds=4214.0,
                        liveness_checked=196, liveness_dead=49, liveness_runs=1)
    assert _fleet_line(night).split()[-2:] == ["partial", "partial"]
    whole = FunnelNight(night=date(2026, 11, 29), runs=(1, 2), artifacts=2, scan_seconds=4214.0,
                        liveness_checked=395, liveness_dead=92, liveness_runs=2)
    assert _fleet_line(whole).split()[-2:] == ["395", "92"]
