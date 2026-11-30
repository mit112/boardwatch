"""Coordinator round-trip, state test d, failure isolation, CLI smoke."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep
from typing import Any

import httpx
import pytest
import respx
from gh_fixtures import BOARD_URL, gh_jobs, snapshot_for
from provider_cases import ProviderCase
from sqlalchemy import Engine, insert, select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings
from boardwatch.providers.base import BoardHealth
from boardwatch.scan.coordinator import run_scan
from boardwatch.store import tables
from boardwatch.store.posting_blobs import posting_body, posting_raw

runner = CliRunner()


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1)


def _add_company(engine: Engine, slug: str, provider: str = "greenhouse") -> int:
    with engine.begin() as conn:
        result = conn.execute(
            insert(tables.companies).values(
                name=slug.title(), provider=provider, slug=slug,
                source="user", watched=True,
            )
        )
        return int(result.inserted_primary_key[0])


def _scan_rows(engine: Engine, company_id: int) -> list[Any]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                select(tables.board_scans)
                .where(tables.board_scans.c.company_id == company_id)
                .order_by(tables.board_scans.c.id)
            ).all()
        )


def _posting(engine: Engine, company_id: int, pid: str | None = None) -> Any:
    with engine.connect() as conn:
        stmt = select(tables.postings, posting_body().label("body_text"), posting_raw().label("raw_json")).where(tables.postings.c.company_id == company_id)
        if pid is not None:
            stmt = stmt.where(tables.postings.c.provider_posting_id == pid)
        return conn.execute(stmt).one()


@pytest.mark.usefixtures("no_real_sleep")
def test_validator_round_trip_across_scans(
    engine: Engine, tmp_path: Path, case: ProviderCase
) -> None:
    _add_company(engine, "acme", case.name)
    url = case.board_url()
    settings = _settings(tmp_path)
    with respx.mock:
        respx.get(url).mock(
            return_value=httpx.Response(
                200, content=case.wrap(case.jobs()[:2]), headers={"ETag": 'W/"rt1"'}
            )
        )
        first = run_scan(engine, settings)
    assert first.complete == 1
    with respx.mock:
        route = respx.get(url).mock(return_value=httpx.Response(304))
        second = run_scan(engine, settings)
    # the validators persisted by the complete apply are attached to the NEXT
    # scan's BoardRequest for the same canonical URL (D22 round trip)
    assert route.calls[0].request.headers["If-None-Match"] == 'W/"rt1"'
    assert second.unchanged == 1


@pytest.mark.usefixtures("no_real_sleep")
def test_stale_validator_triggers_unconditional_refetch(
    engine: Engine, tmp_path: Path, case: ProviderCase
) -> None:
    """A validator older than validator_max_age_hours is dropped: the next scan refetches
    unconditionally (no If-None-Match) rather than trusting a possibly-stale upstream ETag
    forever, which would otherwise yield silent 304s and permanently frozen postings."""
    _add_company(engine, "acme", case.name)
    url = case.board_url()
    settings = _settings(tmp_path)
    with respx.mock:
        respx.get(url).mock(
            return_value=httpx.Response(
                200, content=case.wrap(case.jobs()[:2]), headers={"ETag": 'W/"rt1"'}
            )
        )
        first = run_scan(engine, settings)
    assert first.complete == 1
    # Age the stored validator just past the TTL, then rescan.
    with engine.begin() as conn:
        conn.execute(
            tables.http_cache.update()
            .where(tables.http_cache.c.url == url)
            .values(fetched_at=utcnow() - timedelta(hours=settings.validator_max_age_hours + 1))
        )
    with respx.mock:
        route = respx.get(url).mock(
            return_value=httpx.Response(
                200, content=case.wrap(case.jobs()[:2]), headers={"ETag": 'W/"rt2"'}
            )
        )
        second = run_scan(engine, settings)
    assert "If-None-Match" not in route.calls[0].request.headers
    assert second.complete == 1  # refetched as a full inventory, not `unchanged`


@pytest.mark.usefixtures("no_real_sleep")
def test_d_company_filtered_scan_touches_only_that_board(
    engine: Engine, tmp_path: Path, case: ProviderCase
) -> None:
    acme_url = case.board_url()
    globex_url = case.provider.board_url("globex")
    acme_id = _add_company(engine, "acme", case.name)
    globex_id = _add_company(engine, "globex", case.name)
    settings = _settings(tmp_path)
    tracked = case.jobs()[:1]
    tracked_pid = str(tracked[0][case.id_key])
    # Kept listed through scans 2-3 so the board is never a zero-listing `complete` snapshot —
    # the empty-complete guard (T15) refuses to count a miss for a board it believes is empty.
    other = case.jobs()[1:2]
    with respx.mock:  # scan 1: one posting on each board
        respx.get(acme_url).mock(return_value=httpx.Response(200, content=case.wrap(tracked)))
        respx.get(globex_url).mock(return_value=httpx.Response(200, content=case.wrap(tracked)))
        run_scan(engine, settings)
    with respx.mock:  # scan 2: both boards list a DIFFERENT posting -> tracked posting miss 1
        respx.get(acme_url).mock(return_value=httpx.Response(200, content=case.wrap(other)))
        respx.get(globex_url).mock(return_value=httpx.Response(200, content=case.wrap(other)))
        run_scan(engine, settings)
    assert _posting(engine, acme_id, tracked_pid).consecutive_missing == 1
    assert _posting(engine, globex_id, tracked_pid).consecutive_missing == 1

    with respx.mock:  # scan 3: --company acme ONLY; globex route unmocked on purpose:
        respx.get(acme_url).mock(return_value=httpx.Response(200, content=case.wrap(other)))
        summary = run_scan(engine, settings, company="acme")
        # respx raises on any unmocked request, so touching globex fails loudly

    assert summary.companies == 1
    assert _posting(engine, acme_id, tracked_pid).status == "closed"
    globex_posting = _posting(engine, globex_id, tracked_pid)
    assert globex_posting.status == "open"  # no closure side effects on other boards
    assert globex_posting.consecutive_missing == 1  # no counter side effects either
    assert len(_scan_rows(engine, globex_id)) == 2  # no third scan row for globex


@pytest.mark.usefixtures("no_real_sleep")
def test_failure_isolation_one_failed_board_never_blocks_others(
    engine: Engine, tmp_path: Path, case: ProviderCase
) -> None:
    acme_url = case.board_url()
    globex_url = case.provider.board_url("globex")
    acme_id = _add_company(engine, "acme", case.name)
    globex_id = _add_company(engine, "globex", case.name)
    with respx.mock:
        respx.get(acme_url).mock(return_value=httpx.Response(500))
        respx.get(globex_url).mock(return_value=httpx.Response(200, content=case.wrap(case.jobs()[:2])))
        summary = run_scan(engine, _settings(tmp_path))
    assert summary.failed == 1
    assert summary.complete == 1
    assert summary.errors and "acme" in summary.errors[0]
    assert _scan_rows(engine, acme_id)[-1].status == "failed"
    assert _scan_rows(engine, globex_id)[-1].status == "complete"
    with engine.connect() as conn:
        run_row = conn.execute(select(tables.runs)).one()
    assert run_row.finished_at is not None  # the run still finalizes
    assert run_row.boards_attempted == 2


@pytest.mark.usefixtures("no_real_sleep")
def test_apply_failure_on_one_board_never_aborts_the_scan(
    engine: Engine, tmp_path: Path, case: ProviderCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board whose apply_board raises (a data quirk hitting a DB constraint, as the duplicate
    Workable shortcode did) must cost that board its reach and be counted failed — never abort the
    whole run. The fetch path already isolates per board; the apply call did not, so one bad board
    took every other board's results down with it."""
    from boardwatch.scan import coordinator

    acme_url = case.board_url()
    globex_url = case.provider.board_url("globex")
    acme_id = _add_company(engine, "acme", case.name)
    _add_company(engine, "globex", case.name)
    real_apply = coordinator.apply_board

    def flaky_apply(
        engine_: Engine, snapshot: Any, company_id: int, run_id: int, *,
        pipeline_scan: bool = False, gate_key: str | None = None,
        watermark_at: datetime | None = None,
    ) -> Any:
        if company_id == acme_id:
            raise RuntimeError("boom in apply")
        return real_apply(
            engine_, snapshot, company_id, run_id, pipeline_scan=pipeline_scan, gate_key=gate_key,
            watermark_at=watermark_at,
        )

    monkeypatch.setattr(coordinator, "apply_board", flaky_apply)
    with respx.mock:
        respx.get(acme_url).mock(return_value=httpx.Response(200, content=case.wrap(case.jobs()[:2])))
        respx.get(globex_url).mock(return_value=httpx.Response(200, content=case.wrap(case.jobs()[:2])))
        summary = run_scan(engine, _settings(tmp_path))  # must NOT raise
    assert summary.failed == 1
    assert summary.complete == 1
    assert summary.errors and "acme" in summary.errors[0]
    with engine.connect() as conn:
        run_row = conn.execute(select(tables.runs)).one()
    assert run_row.finished_at is not None  # the run still finalizes despite the apply failure
    assert run_row.boards_attempted == 2


def test_scan_cli_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: ProviderCase) -> None:
    # Rich force-enables terminal rendering when it detects GitHub Actions,
    # injecting ANSI styling that splits the literal option tokens this test
    # asserts on. Neutralize the detection so help renders plainly everywhere.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data_dir = tmp_path / "data"
    help_result = runner.invoke(app, ["scan", "--help"])
    assert help_result.exit_code == 0
    assert "--company" in help_result.stdout and "--provider" in help_result.stdout

    from boardwatch.store.db import ensure_schema, get_engine

    engine = get_engine(data_dir)
    ensure_schema(engine)
    _add_company(engine, "acme", case.name)
    with respx.mock:
        respx.get(case.board_url()).mock(return_value=httpx.Response(200, content=case.wrap(case.jobs()[:2])))
        result = runner.invoke(app, ["--data-dir", str(data_dir), "scan"])
    assert result.exit_code == 0
    assert "Scanned 1 companies" in result.stdout
    assert "open postings" in result.stdout
    assert "boardwatch top" in result.stdout


def test_coordinator_passes_known_posting_ids_after_first_scan(
    engine: Engine, tmp_path: Path
) -> None:
    """Second scan of the same board must carry the ids stored by the first, and the
    configured (non-default) detail_fetch_budget must reach the provider both scans (H6)."""
    seen: list[frozenset[str]] = []
    budgets: list[int] = []

    class _Recorder:
        name = "greenhouse"
        board_hosts = ("boards.greenhouse.io",)
        reads_known_ids = True  # it reads them, so it declares it (T350)

        def board_url(self, slug: str) -> str:
            return (
                f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
                "?content=true&pay_transparency=true"
            )

        def fetch_board(self, fetcher: Any, request: Any) -> Any:
            seen.append(request.known_posting_ids)
            budgets.append(request.detail_budget)
            return snapshot_for(gh_jobs()[:1])

        def healthcheck(self, fetcher: Any, slug: str) -> BoardHealth:
            return BoardHealth.OK

    _add_company(engine, "acme", "greenhouse")
    settings = Settings(
        data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, detail_fetch_budget=7
    )
    providers = {"greenhouse": _Recorder()}

    run_scan(engine, settings, providers=providers)
    run_scan(engine, settings, providers=providers)

    assert seen[0] == frozenset()
    assert seen[1], "second scan must know the posting stored by the first"
    assert budgets == [7, 7]


def test_a_partial_only_scan_is_degraded_success_not_a_systemic_outage(
    engine: Engine, tmp_path: Path
) -> None:
    """Runs 23/26/31/36/37's exact shape: one board attempted, it came back `partial`.

    A `partial` board holds REAL POSTINGS — the scan has usable evidence in hand — so the run
    is degraded success, not the silent-empty-day outage the fatal guard exists to catch
    (owner ruling, 2026-09-20). The predicate used to test only `complete == 0 and unchanged
    == 0`, which counted `partial` as nothing and stamped these five live runs `failed` with
    `errors_json = []` — a fatal sentence and not one error line to justify it. This is the
    standalone caller: it owns the terminal status here, so it is where the status is checked.
    """
    _add_company(engine, "acme", "greenhouse")
    # One job that parses and one that cannot. Greenhouse reports `partial` for a board that
    # still yielded SOME postings, which is the whole point: those postings are the usable
    # evidence that makes this run degraded rather than dark.
    payload = json.dumps({"jobs": [gh_jobs()[0], {"id": 999}]}).encode()
    with respx.mock:
        respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=payload))
        summary = run_scan(engine, _settings(tmp_path))

    assert (summary.companies, summary.complete, summary.unchanged) == (1, 0, 0), (
        f"guard: not the partial-only shape, so this test proves nothing: {summary}"
    )
    assert summary.partial == 1, f"guard: the board did not come back partial: {summary}"
    assert summary.failed == 0, "guard: a failed board would make this the outage case"
    with engine.connect() as conn:
        row = conn.execute(select(tables.runs.c.status, tables.runs.c.errors_json)).one()
    assert row.status == "ok", (
        "a scan holding real postings was classified a systemic outage — `partial` is usable "
        "evidence, and this run is degraded, not dark"
    )
    assert not any("systemic scan outage" in note for note in (row.errors_json or [])), (
        f"the fatal outage sentence was persisted onto a run that succeeded: {row.errors_json}"
    )


def test_a_partial_only_STANDALONE_scan_records_that_it_was_degraded(  # noqa: N802
    engine: Engine, tmp_path: Path
) -> None:
    """The five live instances (runs 23/26/31/36/37) were STANDALONE `boardwatch scan` calls —
    every one has `corpus_evaluated IS NULL`, and two of them ingested 879 and 344 postings.

    T130 correctly stopped calling them fatal. But the degraded alert it added lives in
    `run_pipeline`, which this caller never reaches, so without this the exact measured
    population goes from `failed`-with-a-reason to `ok`-with-nothing — quieter than before the
    fix. `degraded_scan_alert`'s own docstring is the rule being enforced: a run that stops
    being fatal must not become silent.

    Recorded only when `finish`, exactly like the outage sentence beside it: under
    `boardwatch run` the scan is called with `finish=False` and the pipeline records its own
    copy, so appending here too would write one event onto one row twice.
    """
    _add_company(engine, "acme", "greenhouse")
    payload = json.dumps({"jobs": [gh_jobs()[0], {"id": 999}]}).encode()
    with respx.mock:
        respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=payload))
        summary = run_scan(engine, _settings(tmp_path))

    assert (summary.companies, summary.complete, summary.unchanged, summary.partial) == (
        1, 0, 0, 1,
    ), f"guard: not the partial-only shape, so this test proves nothing: {summary}"
    with engine.connect() as conn:
        row = conn.execute(select(tables.runs.c.status, tables.runs.c.errors_json)).one()
    assert row.status == "ok", "guard: T130's status change regressed"
    assert any("scan degraded" in note for note in (row.errors_json or [])), (
        "a standalone partial-only scan recorded NOTHING — it is now quieter than when it "
        f"was wrongly fatal, which is the one outcome the fix must not produce: {row.errors_json}"
    )


def test_a_scan_where_every_board_returned_NOTHING_is_still_fatal_and_says_why(  # noqa: N802
    engine: Engine, tmp_path: Path
) -> None:
    """The control that makes the test above a narrowing rather than a deletion of the guard.

    Zero usable evidence — 0 complete, 0 unchanged AND 0 partial — is the DNS/network-wide
    failure CLAUDE.md's fail-safe table calls fatal ("systemic outage => fatal (prevents the
    silent empty day)"). It stays fatal, and the shared sentence stays on the row: a `failed`
    run nobody can diagnose two weeks later is its own failure.
    """
    _add_company(engine, "acme", "greenhouse")
    with respx.mock:
        respx.get(BOARD_URL).mock(return_value=httpx.Response(500))
        summary = run_scan(engine, _settings(tmp_path))

    assert (summary.companies, summary.complete, summary.unchanged, summary.partial) == (
        1, 0, 0, 0,
    ), f"guard: not the zero-usable-evidence shape: {summary}"
    with engine.connect() as conn:
        row = conn.execute(select(tables.runs.c.status, tables.runs.c.errors_json)).one()
    assert row.status == "failed", "the systemic-outage guard no longer fires on a dark scan"
    assert any("systemic scan outage" in note for note in (row.errors_json or [])), (
        f"the run recorded failed with no reason at all: {row.errors_json}"
    )


def test_an_abort_stops_the_queued_boards_instead_of_fetching_them_all(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T12. `with ThreadPoolExecutor` shuts down with `wait=True` and no `cancel_futures`, so
    aborting out of the result loop left every QUEUED board still to be fetched — under the
    scan lock, for as long as the rest of the fleet takes. On the live 288-board fleet a
    Ctrl-C at board 3 meant waiting out 285 more.

    `KeyboardInterrupt` and not `RuntimeError`, deliberately: a per-board `Exception` is caught
    inside the loop and can never abort it, so an `Exception` here would prove nothing. One
    worker, so the queue is real rather than four parallel fetches that were all going to run.
    """
    from boardwatch.scan import coordinator

    for slug in ("acme", "globex", "initech", "umbrella"):
        _add_company(engine, slug)
    fetched: list[str] = []
    real_fetch = coordinator.fetch_board_job

    def slow_fetch(prov: Any, fetcher: Any, request: Any, *deadline: float) -> Any:
        fetched.append(request.slug)
        # Long enough that the abort below lands while the queue is still queued, rather than
        # after a worker has raced through it.
        sleep(0.2)
        return real_fetch(prov, fetcher, request, *deadline)

    def abort_apply(*_a: Any, **_k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(coordinator, "fetch_board_job", slow_fetch)
    monkeypatch.setattr(coordinator, "apply_board", abort_apply)
    settings = Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, scan_workers=1)
    with respx.mock:
        respx.get(url__startswith="https://").mock(
            return_value=httpx.Response(200, content=gh_jobs())
        )
        with pytest.raises(KeyboardInterrupt):
            run_scan(engine, settings)

    assert fetched, "no board was fetched at all, so this proves nothing"
    assert len(fetched) < 4, (
        f"every queued board kept fetching under the scan lock after the abort: {fetched}"
    )


def test_on_run_started_fires_with_the_minted_id_before_any_board_is_fetched(
    engine: Engine, tmp_path: Path
) -> None:
    """SP2: the pipeline starts the lane stage's background thread from this callback, so it
    must fire with a REAL row already committed to `runs` -- INSIDE the scan lock -- or a lane
    started from it could write rows against an id nothing durable backs yet.
    """
    _add_company(engine, "acme", "greenhouse")
    seen: list[int] = []

    def on_run_started(run_id: int) -> None:
        with engine.connect() as conn:
            row = conn.execute(
                select(tables.runs.c.id).where(tables.runs.c.id == run_id)
            ).one_or_none()
        assert row is not None, "on_run_started fired before the run row was committed"
        seen.append(run_id)

    with respx.mock:
        respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=gh_jobs()))
        summary = run_scan(engine, _settings(tmp_path), on_run_started=on_run_started)

    assert seen == [summary.run_id]


def test_scan_without_console_emits_no_progress(
    engine: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_scan(engine, _settings(tmp_path))
    assert capsys.readouterr().out == ""
