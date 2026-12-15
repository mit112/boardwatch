import os
from datetime import datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from filelock import FileLock
from sqlalchemy import func, insert, select, text, update
from typer.testing import CliRunner

import boardwatch.cli.doctor_cmd as doctor_cmd
from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings
from boardwatch.providers.base import BoardHealth
from boardwatch.registry.validate import CompanyEntry
from boardwatch.scan.coordinator import scan_lease
from boardwatch.scan.health import probe_health
from boardwatch.store import tables
from boardwatch.store.db import DB_FILENAME, ensure_schema, get_engine

runner = CliRunner()


@pytest.fixture(autouse=True)
def _tectonic_present(monkeypatch):
    # These tests are about board health/schema/integrity, not the tectonic probe — isolate
    # them from whatever toolchain happens to be on the machine running the suite (the
    # tectonic check itself is exercised directly in test_doctor_tectonic.py).
    from boardwatch.cli import doctor_cmd
    monkeypatch.setattr(
        doctor_cmd, "check_tectonic",
        lambda: doctor_cmd.TectonicCheck(
            available=True, version="0.17.0", failed=False, warning=None, detail="tectonic 0.17.0"
        ),
    )
    monkeypatch.setattr(doctor_cmd, "check_pdfinfo", lambda: True)


class FakeProvider:
    """healthcheck returns a programmed BoardHealth per slug (ignores the fetcher)."""
    def __init__(self, mapping: dict[str, BoardHealth]) -> None:
        self._m = mapping
    def healthcheck(self, fetcher, slug: str) -> BoardHealth:
        return self._m[slug]


def _engine(tmp_path):
    eng = get_engine(tmp_path)
    ensure_schema(eng)
    return eng


def _watch(eng, provider, slug, last_ok_at=None):
    with eng.begin() as conn:
        conn.execute(insert(tables.companies).values(
            name=slug, provider=provider, slug=slug, source="user",
            watched=True, last_ok_at=last_ok_at,
        ))


def _settings(tmp_path):
    return Settings(data_dir=tmp_path, config_dir=tmp_path)


def _ok_at(eng, slug):
    with eng.connect() as conn:
        return conn.execute(
            select(tables.companies.c.last_ok_at).where(tables.companies.c.slug == slug)
        ).scalar_one()


def test_all_http_error_reachable_nonzero_preserves_last_ok_at(tmp_path) -> None:
    eng = _engine(tmp_path)
    from datetime import datetime
    prior = datetime(2026, 1, 1)
    _watch(eng, "greenhouse", "acme", last_ok_at=prior)
    providers = {"greenhouse": FakeProvider({"acme": BoardHealth.ERROR})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.actionable is True                              # ERROR is actionable
    assert report.connectivity[0].reachable is True               # a 500 still answered
    assert _ok_at(eng, "acme") == prior                           # preserved on ERROR


def test_all_transport_error_unreachable_nonzero(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "lever", "globex")
    providers = {"lever": FakeProvider({"globex": BoardHealth.UNREACHABLE})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.actionable is True
    assert report.connectivity[0].reachable is False


def test_ok_and_empty_advance_last_ok_at(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "live")
    _watch(eng, "greenhouse", "blank")
    providers = {"greenhouse": FakeProvider({"live": BoardHealth.OK, "blank": BoardHealth.EMPTY})}
    probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert _ok_at(eng, "live") is not None and _ok_at(eng, "blank") is not None


def test_all_healthy_exit_zero_and_writes(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    providers = {"greenhouse": FakeProvider({"acme": BoardHealth.OK})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.actionable is False
    assert _ok_at(eng, "acme") is not None  # OK wrote last_ok_at


def test_dead_board_is_actionable(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    providers = {"greenhouse": FakeProvider({"acme": BoardHealth.DEAD})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.actionable is True
    assert report.connectivity[0].reachable is True  # a 404 still answered


def test_mixed_one_dead_one_ok_provider_reachable(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "dead1")
    _watch(eng, "greenhouse", "ok1")
    providers = {"greenhouse": FakeProvider({"dead1": BoardHealth.DEAD, "ok1": BoardHealth.OK})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.connectivity[0].reachable is True  # ≥1 HTTP-backed ⇒ reachable


def test_offline_writes_nothing(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    providers = {"greenhouse": FakeProvider({"acme": BoardHealth.OK})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers, offline=True)
    assert report.board_health == {} and _ok_at(eng, "acme") is None  # no probe, no write


@pytest.fixture()
def _one_starter(monkeypatch):
    # zero-watch fallback probes the first starter catalog entry per provider
    monkeypatch.setattr(
        "boardwatch.scan.health.load_catalog",
        lambda *a, **k: [CompanyEntry(name="Seed", provider="ashby", slug="seed", tags=["starter"])],
    )
    monkeypatch.setattr(
        "boardwatch.scan.health.starter_entries", lambda entries: list(entries)
    )


@pytest.mark.parametrize(
    ("status", "actionable"),
    [(BoardHealth.UNREACHABLE, True), (BoardHealth.DEAD, False), (BoardHealth.ERROR, False)],
)
def test_zero_watch_fallback_no_writes(tmp_path, _one_starter, status, actionable) -> None:
    # provider 'ashby' has zero watches → fallback probe; ZERO DB writes in every case;
    # UNREACHABLE ⇒ actionable; DEAD/ERROR ⇒ informational (exit zero absent other failures),
    # explicitly contrasted with a watched-board ERROR which IS actionable (asserted above)
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")  # a different provider has a watch; ashby has none
    providers = {
        "greenhouse": FakeProvider({"acme": BoardHealth.OK}),
        "ashby": FakeProvider({"seed": status}),
    }
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    ashby_line = next(c for c in report.connectivity if c.provider == "ashby")
    assert ashby_line.from_fallback is True
    assert (report.actionable is True) == actionable  # greenhouse OK is non-actionable; fallback rule
    # ISOLATED no-write claim: the fallback probes a catalog entry with NO watched row, so it must
    # create/touch NO ashby company row (the watched greenhouse row IS written by its own OK probe)
    assert _provider_row_count(eng, "ashby") == 0


def _provider_row_count(eng, provider):
    with eng.connect() as conn:
        return conn.execute(
            select(func.count()).select_from(tables.companies)
            .where(tables.companies.c.provider == provider)
        ).scalar_one()


@pytest.mark.usefixtures("no_real_sleep")
def test_scan_complete_and_unchanged_are_not_health_writers(tmp_path) -> None:
    # sole-writer guarantee (complements state test c): NEITHER a complete NOR an unchanged scan
    # touches last_health/last_ok_at. Reuse the run_scan + respx harness.
    import json

    import httpx
    import respx

    from boardwatch.providers.greenhouse import GreenhouseProvider
    from boardwatch.scan.coordinator import run_scan

    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    settings = _settings(tmp_path)
    url = GreenhouseProvider().board_url("acme")
    with respx.mock:  # scan 1: a complete inventory (empty board), with validators
        respx.get(url).mock(return_value=httpx.Response(
            200, content=json.dumps({"jobs": []}).encode(), headers={"ETag": 'W/"x"'}))
        run_scan(eng, settings)
    with respx.mock:  # scan 2: 304 → unchanged
        respx.get(url).mock(return_value=httpx.Response(304))
        run_scan(eng, settings)
    with eng.connect() as conn:
        row = conn.execute(
            select(tables.companies.c.last_health, tables.companies.c.last_ok_at)
            .where(tables.companies.c.slug == "acme")
        ).one()
    assert row.last_health is None and row.last_ok_at is None  # doctor is the ONLY writer


def test_cli_stale_board_is_informational_not_failure(tmp_path, monkeypatch) -> None:
    # a board with an OLD last-complete scan renders, but staleness ALONE does not fail (exit 0)
    def old_scan(eng):
        with eng.begin() as conn:
            # `status` stated, not left to the column default: that default is `running`, so
            # omitting it built a CLOSED row still marked running — a shape no write path can
            # produce, and one `doctor` now (correctly) fails on.
            run = conn.execute(insert(tables.runs).values(
                started_at=datetime(2025, 1, 1), finished_at=datetime(2025, 1, 1),
                status="ok")).inserted_primary_key[0]
            cid = conn.execute(select(tables.companies.c.id)
                               .where(tables.companies.c.slug == "acme")).scalar_one()
            conn.execute(insert(tables.board_scans).values(
                run_id=run, company_id=cid, started_at=datetime(2025, 1, 1),
                finished_at=datetime(2025, 1, 1), status="complete", postings_listed=0))
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=old_scan)
    assert result.exit_code == 0  # OK probe + only stale → not actionable
    assert "ago" in result.stdout  # the stale age is rendered as a duration ("…d ago")


def test_cli_integrity_failure_exits_nonzero(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("boardwatch.cli.doctor_cmd._integrity_check", lambda conn: "malformed")
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK})
    assert result.exit_code == 1 and "malformed" in result.stdout


# ---- CLI: exit code, mid-scan render, schema mismatch ----
def _cli(tmp_path, monkeypatch, mapping, *, extra=None, provider="greenhouse"):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, provider, "acme")
    if extra:
        extra(eng)
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {provider: FakeProvider(mapping)},
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())
    return runner.invoke(app, ["--data-dir", str(data), "doctor"])


def test_doctor_footnotes_smartrecruiters_empty_boards(tmp_path, monkeypatch) -> None:
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.EMPTY}, provider="smartrecruiters")
    out = result.stdout.lower()
    assert "unverifiable" in out or "cannot distinguish" in out


def test_doctor_does_not_footnote_greenhouse_empty_boards(tmp_path, monkeypatch) -> None:
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.EMPTY}, provider="greenhouse")
    assert "unverifiable" not in result.stdout.lower()


def test_fallback_probes_a_nonstarter_entry_for_new_provider(tmp_path) -> None:
    """A zero-watch provider whose only catalog entry is non-starter is still reachable
    (M3 decouple): doctor must not print a permanent NO."""
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")  # a different provider has a watch; workable has none
    providers = {
        "greenhouse": FakeProvider({"acme": BoardHealth.OK}),
        "workable": FakeProvider({"rokt": BoardHealth.OK}),
    }
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    workable_line = next(c for c in report.connectivity if c.provider == "workable")
    assert workable_line.reachable is True
    assert workable_line.from_fallback is True


@pytest.mark.parametrize(("status", "exit_code"), [(BoardHealth.OK, 0), (BoardHealth.DEAD, 1)])
def test_cli_exit_code(tmp_path, monkeypatch, status, exit_code) -> None:
    result = _cli(tmp_path, monkeypatch, {"acme": status})
    assert result.exit_code == exit_code


def test_cli_renders_mid_scan(tmp_path, monkeypatch) -> None:
    def open_run(eng):
        with eng.begin() as conn:
            # A genuinely fresh started_at: the reaper (P3 slice 2) now drains anything
            # older than reap_stale_after_hours, and a fixed past date would be reaped
            # before doctor's "in progress" check ever saw it as still running.
            conn.execute(insert(tables.runs).values(started_at=utcnow(), finished_at=None))
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=open_run)
    assert "in progress" in result.stdout


def test_doctor_survives_a_reap_failure_and_still_prints_diagnostics(tmp_path, monkeypatch) -> None:
    """A reap write can contend with a concurrent `run` under the busy_timeout and raise.
    `doctor` must stay usable — print its diagnostics and compute its exit code from the real
    health check — rather than crash before any of that ever prints."""
    from boardwatch.cli import doctor_cmd

    def boom(engine, *, older_than):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(doctor_cmd, "reap_stale_runs", boom)
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK})

    assert result.exit_code == 0, result.output
    assert "stale-run reap failed" in result.output
    assert "integrity" in result.output.lower()


def test_doctor_reaps_a_stale_running_row_and_reports_it(tmp_path, monkeypatch) -> None:
    def stale_run(eng):
        with eng.begin() as conn:
            conn.execute(insert(tables.runs).values(started_at=datetime(2020, 1, 1), finished_at=None))
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=stale_run)

    assert "reaped" in result.stdout.lower()
    with get_engine(tmp_path / "data").connect() as conn:
        row = conn.execute(
            select(tables.runs.c.status, tables.runs.c.finished_at)
        ).one()
    assert row.status == "failed"
    assert row.finished_at is not None


def test_doctor_reaps_nothing_on_a_clean_db(tmp_path, monkeypatch) -> None:
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK})
    assert "reaped" not in result.stdout.lower()


def test_cli_schema_mismatch_exits_nonzero(tmp_path, monkeypatch) -> None:
    def corrupt(eng):
        with eng.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = 'deadbeef'"))
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=corrupt)
    assert result.exit_code == 1 and "MISMATCH" in result.stdout


def test_cli_offline_renders_not_checked_and_stored(tmp_path, monkeypatch) -> None:
    def seed(eng):
        with eng.begin() as conn:
            conn.execute(update(tables.companies).where(tables.companies.c.slug == "acme")
                         .values(last_health="ok", last_ok_at=datetime(2026, 1, 1)))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, "greenhouse", "acme")
    seed(eng)
    result = runner.invoke(app, ["--data-dir", str(data), "doctor", "--offline"])
    assert result.exit_code == 0
    assert "not checked" in result.stdout and "stored" in result.stdout


def test_provider_with_no_watch_and_no_registry_entry_renders_not_checked(tmp_path, monkeypatch) -> None:
    # Workday ships no registry entry by design (rule R8), so its fallback probes nothing.
    # "NO" would be a false negative: nothing was checked.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, "greenhouse", "acme")
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {
            "greenhouse": FakeProvider({"acme": BoardHealth.OK}),
            "noregistry": FakeProvider({}),
        },
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())
    result = runner.invoke(app, ["--data-dir", str(data), "doctor"])
    assert "not checked (no registry entry)" in result.output


def test_doctor_shows_a_description_in_the_command_list() -> None:
    """Typer renders a command's docstring as its --help description. `doctor` had a
    bare comment where the docstring belongs, so its row rendered blank."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Connectivity" in result.stdout


def test_doctor_flags_a_closed_row_still_marked_running(tmp_path, monkeypatch) -> None:
    """`status='running'` WITH `finished_at` set is unreachable through every write path.

    `record_scan_run(finished=True)`, `finish_run` and `reap_stale_runs` each stamp
    `finished_at` and `status` in the same UPDATE, so only a schema backfill (what
    `p0_run_status`'s `DEFAULT 'running'` did) or direct surgery can produce this. The reaper
    cannot drain it either — it requires `finished_at IS NULL` — so without this check the row
    is invisible and permanent. Asserted on the exit code as well as the text: a diagnostic
    that prints and still exits 0 is one nobody acts on.
    """
    def closed_but_running(eng):
        with eng.begin() as conn:
            conn.execute(
                insert(tables.runs).values(
                    started_at=datetime(2026, 1, 1), finished_at=datetime(2026, 1, 2),
                    status="running",
                )
            )
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=closed_but_running)

    assert result.exit_code == 1, result.output
    assert "no write path can produce" in result.output
    # The reaper must NOT have been what cleared it: the row is still there, untouched, which
    # is exactly why the invariant has to be reported rather than drained.
    assert "reaped" not in result.stdout.lower()


def test_doctor_does_not_flag_a_normally_closed_row(tmp_path, monkeypatch) -> None:
    """The negative control. A row closed with a terminal status is the normal shape and must
    not trip the invariant — otherwise the check would fire on every healthy database and be
    turned off within a day."""
    def closed_ok(eng):
        with eng.begin() as conn:
            conn.execute(
                insert(tables.runs).values(
                    started_at=datetime(2026, 1, 1), finished_at=datetime(2026, 1, 2),
                    status="ok",
                )
            )
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=closed_ok)

    assert result.exit_code == 0, result.output
    assert "no write path can produce" not in result.output


# ---- cross-provider migration suggestions ----
def test_probe_health_suggests_a_migration_for_a_dead_board(tmp_path) -> None:
    # a dead workday board whose company (tenant `veeva`) is live on lever -> a suggestion
    eng = _engine(tmp_path)
    dead = "veeva.wd5.myworkdayjobs.com/veeva/veeva_external"
    _watch(eng, "workday", dead)
    providers = {
        "workday": FakeProvider({dead: BoardHealth.DEAD}),
        "greenhouse": FakeProvider({"veeva": BoardHealth.EMPTY}),
        "lever": FakeProvider({"veeva": BoardHealth.OK}),
        "ashby": FakeProvider({"veeva": BoardHealth.EMPTY}),
        "workable": FakeProvider({"veeva": BoardHealth.EMPTY}),
    }
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert [(m.old_provider, m.new_provider, m.new_slug) for m in report.migrations] == [
        ("workday", "lever", "veeva")
    ]


def test_probe_health_reports_no_migration_when_all_boards_healthy(tmp_path) -> None:
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    providers = {"greenhouse": FakeProvider({"acme": BoardHealth.OK})}
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert report.migrations == []  # healthy boards trigger no cross-provider probe


def test_doctor_cli_prints_a_migration_suggestion(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    dead = "veeva.wd5.myworkdayjobs.com/veeva/veeva_external"
    _watch(eng, "workday", dead)
    providers = {
        "workday": FakeProvider({dead: BoardHealth.DEAD}),
        "greenhouse": FakeProvider({"veeva": BoardHealth.EMPTY}),
        "lever": FakeProvider({"veeva": BoardHealth.OK}),
        "ashby": FakeProvider({"veeva": BoardHealth.EMPTY}),
        "workable": FakeProvider({"veeva": BoardHealth.EMPTY}),
    }
    monkeypatch.setattr("boardwatch.scan.health.default_providers", lambda: providers)
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())
    result = runner.invoke(app, ["--data-dir", str(data), "doctor"])
    assert result.exit_code == 1, result.output  # the dead board is actionable
    # collapse whitespace: rich wraps the command to the (narrow) test console width
    collapsed = " ".join(result.output.split())
    assert "Possible board migrations" in collapsed
    assert "companies add lever:veeva" in collapsed


def test_migration_on_an_empty_board_does_not_flip_the_exit_code(tmp_path) -> None:
    # EMPTY is a migration trigger but is NOT in _WATCHED_ACTIONABLE; a suggestion for an EMPTY
    # board must leave the exit code at 0 (the feature is informational). DEAD boards are already
    # actionable, so only an EMPTY-triggered suggestion exercises this boundary.
    eng = _engine(tmp_path)
    _watch(eng, "greenhouse", "acme")
    providers = {
        "greenhouse": FakeProvider({"acme": BoardHealth.EMPTY}),
        "lever": FakeProvider({"acme": BoardHealth.OK}),
        "ashby": FakeProvider({"acme": BoardHealth.EMPTY}),
        "workable": FakeProvider({"acme": BoardHealth.EMPTY}),
    }
    report = probe_health(eng, _settings(tmp_path), fetcher=object(), providers=providers)
    assert [(m.new_provider, m.new_slug) for m in report.migrations] == [("lever", "acme")]
    assert report.actionable is False  # informational: an EMPTY board + a suggestion stays exit 0


# ---- T166: the stale-run reap takes the scan lease, scoped to just the reap ----


def _run_rows(eng):
    with eng.connect() as conn:
        return [tuple(row) for row in conn.execute(select(tables.runs)).all()]


def _seed_stale_running_row(eng) -> None:
    with eng.begin() as conn:
        conn.execute(insert(tables.runs).values(started_at=datetime(2020, 1, 1), finished_at=None))


def test_doctor_skips_the_reap_when_another_process_holds_the_scan_lease(tmp_path, monkeypatch) -> None:
    """A live `run`/pipeline holds `scan.lock` for its whole run (T133); `doctor`'s reap must
    be refused rather than reaping a row that run might still be updating. Exit code and the
    rest of `doctor`'s diagnostics stay exactly as an ordinary reap-exception path is today:
    swallowed, printed, no crash — a held lease is just another kind of reap that cannot run."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, "greenhouse", "acme")
    _seed_stale_running_row(eng)
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {"greenhouse": FakeProvider({"acme": BoardHealth.OK})},
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())

    before = _run_rows(eng)
    holder = FileLock(str(data / "scan.lock"))
    holder.acquire()
    try:
        result = runner.invoke(app, ["--data-dir", str(data), "doctor"])
    finally:
        holder.release()

    assert result.exit_code == 0, result.output  # health is OK; a skipped reap must not flip this
    assert _run_rows(eng) == before, "the runs table changed even though the scan lease was held"
    assert "stale-run reap skipped" in result.output.lower()
    assert "reaped" not in result.output.lower()  # the reaped-count line must not have printed


def test_doctor_reaps_the_stale_row_when_no_lease_is_held(tmp_path, monkeypatch) -> None:
    """Control: with nobody holding `scan.lock`, the reap still runs exactly as it does today."""
    result = _cli(tmp_path, monkeypatch, {"acme": BoardHealth.OK}, extra=_seed_stale_running_row)

    assert result.exit_code == 0, result.output
    assert "reaped" in result.output.lower()
    with get_engine(tmp_path / "data").connect() as conn:
        row = conn.execute(select(tables.runs.c.status, tables.runs.c.finished_at)).one()
    assert row.status == "failed"
    assert row.finished_at is not None


def test_doctor_releases_the_scan_lease_after_the_reap(tmp_path, monkeypatch) -> None:
    """The wrap wraps ONLY the reap statement, not the rest of `doctor` — so a `scan_lease`
    acquired immediately after `doctor` returns must succeed."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, "greenhouse", "acme")
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {"greenhouse": FakeProvider({"acme": BoardHealth.OK})},
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())

    result = runner.invoke(app, ["--data-dir", str(data), "doctor"])
    assert result.exit_code == 0, result.output

    settings = _settings(data)
    with scan_lease(settings):
        pass  # raises ScanLockHeldError (via a Timeout) if doctor leaked the lease


def test_doctor_releases_the_lease_before_the_rest_of_its_diagnostics_run(tmp_path, monkeypatch) -> None:
    """Narrower than "released after the whole command returns": the lease must already be
    free by the time `doctor` reaches its post-reap diagnostics (freshness, schema, tectonic,
    ...), not merely by the time the process exits. Probes mid-invocation via
    `last_complete_scan_ages`, the first thing `doctor` calls right after the reap block, on
    every branch (success, skip, failure) — a lease scoped to the whole command instead of
    just the reap would still be held here."""
    from boardwatch.store.queries import last_complete_scan_ages as real_last_complete_scan_ages

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    data = tmp_path / "data"
    eng = _engine(data)
    _watch(eng, "greenhouse", "acme")
    _seed_stale_running_row(eng)
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {"greenhouse": FakeProvider({"acme": BoardHealth.OK})},
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())

    probed: list[bool] = []

    def probe(conn):
        lock = FileLock(str(data / "scan.lock"))
        lock.acquire(timeout=0)  # Timeout here means doctor's lease is still held mid-run
        lock.release()
        probed.append(True)
        return real_last_complete_scan_ages(conn)

    monkeypatch.setattr("boardwatch.cli.doctor_cmd.last_complete_scan_ages", probe)
    result = runner.invoke(app, ["--data-dir", str(data), "doctor"])

    assert probed, "the probe point was never reached"
    assert result.exit_code == 0, result.output


# ---- T289: store volume and background permission (pure helpers + CLI wiring) ----
# Expected values are the ticket's wording: free < size warns, equal does not, an
# unreadable size prints `unknown` (never 0), and neither note moves the exit code.


def _usage(free: int):
    return SimpleNamespace(free=free)


def _store_dir(tmp_path, *, db_bytes: int = 100, wal_bytes: int | None = None, name="data"):
    data = tmp_path / name
    data.mkdir(parents=True, exist_ok=True)
    (data / DB_FILENAME).write_bytes(b"x" * db_bytes)
    if wal_bytes is not None:
        (data / f"{DB_FILENAME}-wal").write_bytes(b"y" * wal_bytes)
    return data


def _run_doctor(tmp_path, monkeypatch, *options: str):
    """`doctor` over a healthy one-board store, so only these checks can change its output."""
    data = tmp_path / "data"
    _watch(_engine(data), "greenhouse", "acme")
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(
        "boardwatch.scan.health.default_providers",
        lambda: {"greenhouse": FakeProvider({"acme": BoardHealth.OK})},
    )
    monkeypatch.setattr("boardwatch.scan.health.Fetcher", lambda settings: object())
    return runner.invoke(app, ["--data-dir", str(data), "doctor", *options])


@pytest.fixture()
def _no_mac_volume_notes(monkeypatch):
    """Keep CLI output quiet about drives/permissions; the pure tests cover those notes."""
    monkeypatch.setattr(doctor_cmd, "background_permission_folders", lambda *a, **k: [])


def test_store_line_prints_resolved_dir_size_and_free(tmp_path, monkeypatch) -> None:
    data = _store_dir(tmp_path)
    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", lambda p: _usage(5000))
    check = doctor_cmd.check_store_volume(data, platform="linux")
    assert check.resolved_dir == data.resolve()
    assert check.store_bytes == 100
    assert check.free_bytes == 5000
    assert check.low_space is False
    assert check.volume_name is None


def test_internal_disk_on_darwin_has_no_volume_name(tmp_path, monkeypatch) -> None:
    data = _store_dir(tmp_path)
    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", lambda p: _usage(5000))
    check = doctor_cmd.check_store_volume(data, platform="darwin")
    assert check.volume_name is None
    assert check.low_space is False


@pytest.mark.parametrize(
    ("free", "wal_bytes", "low_space"),
    [
        (249, 150, True),   # one byte below db+wal (100 + 150) warns
        (250, 150, False),  # exactly equal is enough: no warning
        (251, 150, False),  # above: no warning
        (99, None, True),   # no WAL file: free below the db alone warns
        (100, None, False), # no WAL file, exactly the db size: no warning
        (101, None, False),
    ],
)
def test_free_space_boundary_against_store_size(
    tmp_path, monkeypatch, free, wal_bytes, low_space
) -> None:
    data = _store_dir(tmp_path, db_bytes=100, wal_bytes=wal_bytes)
    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", lambda p: _usage(free))
    check = doctor_cmd.check_store_volume(data, platform="linux")
    expected_size = 100 + (0 if wal_bytes is None else wal_bytes)
    assert check.store_bytes == expected_size
    assert check.free_bytes == free
    assert check.low_space is low_space


def test_unreadable_disk_usage_prints_unknown_and_never_warns(tmp_path, monkeypatch) -> None:
    data = _store_dir(tmp_path)
    consulted = []

    def boom(path):
        consulted.append(path)
        raise OSError("no such drive")

    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", boom)
    check = doctor_cmd.check_store_volume(data, platform="linux")
    assert check.free_bytes is None
    assert check.low_space is False
    assert doctor_cmd._format_bytes(check.free_bytes) == "unknown"
    assert consulted == [data.resolve()]


def test_missing_database_reads_unknown_not_zero(tmp_path, monkeypatch) -> None:
    data = tmp_path / "empty"
    data.mkdir()
    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", lambda p: _usage(5000))
    check = doctor_cmd.check_store_volume(data, platform="linux")
    assert check.store_bytes is None
    assert check.low_space is False


def test_unreadable_store_file_reads_unknown(tmp_path, monkeypatch) -> None:
    data = _store_dir(tmp_path)
    monkeypatch.setattr("os.stat", lambda p, *a, **k: (_ for _ in ()).throw(OSError("denied")))
    # doctor's own stat raises for every path; check_store_volume must swallow it.
    check = doctor_cmd.check_store_volume(data, platform="linux")
    assert check.store_bytes is None
    assert check.low_space is False


@pytest.mark.parametrize(
    ("mount", "platform", "expected"),
    [
        (PurePosixPath("/Volumes/External/data"), "darwin", "External"),
        (PurePosixPath("/Volumes/External"), "darwin", "External"),
        (PurePosixPath("/Volumes"), "darwin", None),
        (PurePosixPath("/System/Volumes/Data"), "darwin", None),
        (PurePosixPath("/Volumes/External/data"), "linux", None),
        (PurePosixPath("/Volumes/External/data"), "win32", None),
    ],
)
def test_volume_name_only_for_a_top_level_volumes_mount(mount, platform, expected) -> None:
    assert doctor_cmd._volume_name(mount, platform=platform) == expected


def test_a_linked_database_file_is_followed_to_its_own_drive(tmp_path, monkeypatch) -> None:
    """The data dir or the file in it can be a link; the drive is the one the file is really on."""
    target = Path("/Volumes/ExternalDrive/boardwatch") / DB_FILENAME
    link = tmp_path / "data" / DB_FILENAME
    monkeypatch.setattr(doctor_cmd.shutil, "disk_usage", lambda p: _usage(5000))
    monkeypatch.setattr(
        doctor_cmd.os.path, "realpath", lambda p: str(target if Path(p) == link else p)
    )
    monkeypatch.setattr(doctor_cmd.os.path, "ismount", lambda p: Path(p) == target.parent.parent)
    check = doctor_cmd.check_store_volume(link.parent, platform="darwin")
    assert check.resolved_dir == target.parent
    assert check.volume_name == "ExternalDrive"


def test_the_permission_note_covers_every_folder_a_run_uses(tmp_path, monkeypatch) -> None:
    asked: list[Path] = []

    def record(paths, *, home, platform):
        asked.extend(paths)
        return []

    monkeypatch.setattr(doctor_cmd, "background_permission_folders", record)
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    expected = {
        tmp_path / "data", tmp_path / "cfg",
        Path.home() / "boardwatch-applications", Path.home() / "boardwatch-queue",
    }
    assert set(asked) == {Path(os.path.realpath(path)) for path in expected}


def test_mount_point_walks_up_to_the_mount(tmp_path, monkeypatch) -> None:
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    monkeypatch.setattr(
        doctor_cmd.os.path, "ismount", lambda p: Path(p) == tmp_path / "a"
    )
    assert doctor_cmd._mount_point(deep) == tmp_path / "a"


def test_cli_prints_store_line_and_volume_note(
    tmp_path, monkeypatch, _no_mac_volume_notes
) -> None:
    monkeypatch.setattr(
        doctor_cmd, "check_store_volume",
        lambda d, *, platform: doctor_cmd.StoreVolumeCheck(
            resolved_dir=Path("/Volumes/ExternalDrive/boardwatch"),
            store_bytes=100, free_bytes=1000, low_space=False,
            volume_name="ExternalDrive",
        ),
    )
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "store:" in out
    assert str(Path("/Volumes/ExternalDrive/boardwatch")) in out
    assert "100 B" in out and "1000 B" in out
    assert "The store is on the drive `ExternalDrive`" in out
    assert "less free space than the store itself" not in out


def test_cli_low_space_warns_yellow_but_exit_code_unchanged(
    tmp_path, monkeypatch, _no_mac_volume_notes
) -> None:
    monkeypatch.setattr(
        doctor_cmd, "check_store_volume",
        lambda d, *, platform: doctor_cmd.StoreVolumeCheck(
            resolved_dir=Path("/somewhere/data"), store_bytes=250, free_bytes=249,
            low_space=True, volume_name=None,
        ),
    )
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output  # healthy doctor: warning must not fail it
    out = " ".join(result.output.split())
    assert "The drive holding the store has less free space than the store itself." in out
    assert "free some space before upgrading" in out


def test_cli_offline_still_prints_the_store_line(
    tmp_path, monkeypatch, _no_mac_volume_notes
) -> None:
    monkeypatch.setattr(
        doctor_cmd.shutil, "disk_usage", lambda p: _usage(1000)
    )
    result = _run_doctor(tmp_path, monkeypatch, "--offline")
    assert result.exit_code == 0, result.output
    assert "store:" in result.output
    assert "not checked" in result.output


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (PurePosixPath("/Volumes/Drive/data"), PurePosixPath("/Volumes/Drive")),
        (PurePosixPath("/Volumes/Drive"), PurePosixPath("/Volumes/Drive")),
        (PurePosixPath("/homes/someone/Desktop/work"), PurePosixPath("/homes/someone/Desktop")),
        (PurePosixPath("/homes/someone/Documents/work"), PurePosixPath("/homes/someone/Documents")),
        (PurePosixPath("/homes/someone/Downloads/work"), PurePosixPath("/homes/someone/Downloads")),
        (
            PurePosixPath("/homes/someone/Library/Mobile Documents/work"),
            PurePosixPath("/homes/someone/Library/Mobile Documents"),
        ),
        (PurePosixPath("/homes/someone/Somewhere/else"), None),
        (PurePosixPath("/homes/someone/Documents-old/work"), None),  # prefix look-alike
        (PurePosixPath("/homes/someone/Desktop-old/work"), None),
        (PurePosixPath("/homes/someone/Downloads2/work"), None),
        (PurePosixPath("/Volumes"), None),
    ],
)
def test_protected_folder_matches_whole_parts(path, expected) -> None:
    assert doctor_cmd._protected_folder(path, PurePosixPath("/homes/someone")) == expected


def test_background_permission_folders_dedupes_and_keeps_order() -> None:
    home = PurePosixPath("/homes/someone")
    paths = [
        PurePosixPath("/homes/someone/Documents/a"),
        PurePosixPath("/Volumes/Drive/data"),
        PurePosixPath("/homes/someone/Documents/b"),
        PurePosixPath("/homes/someone/Desktop/c"),
        PurePosixPath("/homes/someone/Safe/d"),
    ]
    folders = doctor_cmd.background_permission_folders(paths, home=home, platform="darwin")
    assert folders == [
        PurePosixPath("/homes/someone/Documents"),
        PurePosixPath("/Volumes/Drive"),
        PurePosixPath("/homes/someone/Desktop"),
    ]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_background_permission_folders_empty_off_darwin(platform) -> None:
    home = PurePosixPath("/homes/someone")
    folders = doctor_cmd.background_permission_folders(
        [PurePosixPath("/homes/someone/Documents/a"), PurePosixPath("/Volumes/Drive/data")],
        home=home, platform=platform,
    )
    assert folders == []


def test_linux_cli_prints_no_macos_notes(tmp_path, monkeypatch) -> None:
    """On Linux doctor prints the store line but neither macOS note."""
    monkeypatch.setattr(
        doctor_cmd.shutil, "disk_usage", lambda p: _usage(1000)
    )
    monkeypatch.setattr(doctor_cmd.sys, "platform", "linux")
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert "store:" in result.output
    assert "macOS asks before" not in result.output
    assert "The store is on the drive" not in result.output


def test_red_bracket_volume_name_prints_literally(tmp_path, monkeypatch) -> None:
    """A folder named `[red]` must print as text, not as rich markup."""
    monkeypatch.setattr(
        doctor_cmd, "check_store_volume",
        lambda d, *, platform: doctor_cmd.StoreVolumeCheck(
            resolved_dir=Path("/Volumes/[red]/boardwatch"), store_bytes=100,
            free_bytes=1000, low_space=False, volume_name="[red]",
        ),
    )
    monkeypatch.setattr(doctor_cmd, "background_permission_folders", lambda *a, **k: [])
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "`[red]`" in out
    assert str(Path("/Volumes/[red]/boardwatch")) in out


def test_background_permission_note_prints_once_per_folder(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        doctor_cmd.shutil, "disk_usage", lambda p: _usage(1000)
    )
    monkeypatch.setattr(doctor_cmd.sys, "platform", "darwin")
    monkeypatch.setattr(
        doctor_cmd, "background_permission_folders",
        lambda paths, *, home, platform: [PurePosixPath("/homes/someone/Documents")],
    )
    result = _run_doctor(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "macOS asks before a background job may use `/homes/someone/Documents`" in out
    assert out.count("doctor cannot read that setting") == 1
