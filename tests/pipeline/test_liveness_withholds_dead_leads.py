"""P6 item 6 end to end — Gate P6's "0 dead postings reaching the lead list" clause.

Measured on the live store 2026-08-10, which is why this slice is shaped the way it is:

- **0** open postings are stale beyond 30 days — beyond 7, in fact. `CLOSE_AFTER_MISSES = 2` in
  `scan/apply.py` already closes anything absent from two complete board fetches, so staleness
  is not the leak and nothing here re-implements it.
- **216** open postings sit at `consecutive_missing = 1`: seen on a board, then absent once. That
  is the population this check exists for — the window between a requisition closing and the
  scanner noticing.
- A 12-URL probe on 2026-08-10 found the 404 signal has low RECALL (7 of 8 already-closed
  Workday/Ashby postings still answered 200) and did find a genuinely dead OPEN posting
  (`jobs.lever.co/palantir/…`, `consecutive_missing = 1`). Low recall is acceptable; a false
  positive is not, which is why fail-open is asserted here in more cases than `dead` is.

These tests never touch the network: the prober is injected, exactly as production injects the
real one from `run_cmd`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import insert, select

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import Liveness
from boardwatch.core.settings import load_settings
from boardwatch.pipeline import runner as runner_module
from boardwatch.pipeline.liveness import check_leads
from boardwatch.pipeline.runner import _zero_output_guard, run_pipeline
from boardwatch.store import tables
from boardwatch.store.application_destinations import record_application_destination
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.ledger_queries import load_dispositions
from boardwatch.store.posting_blobs import insert_posting
from tests.conftest import write_test_resume_template

runner_input = "3\nacme\nBackend engineer: Python, Go, PostgreSQL.\n\n\n\nn\nn\nsoftware\n"
BODY = "We are hiring a backend engineer to work on Python and PostgreSQL services."


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _seed_posting(data_dir: Path, n: int, *, url: str | None = None) -> int:
    engine = get_engine(data_dir)
    ensure_schema(engine)
    now = utcnow()
    with engine.begin() as conn:
        company_id = int(
            conn.execute(
                insert(tables.companies).values(
                    # T89: `greenhouse` rows leave the URL candidate set for the ATS list-API
                    # half of the death sweep, and these postings are seeded to exercise the URL
                    # path. `jobapps` has no list endpoint, so it stays on it.
                    name=f"Acme{n}", provider="jobapps", slug=f"acme{n}",
                    source="user", watched=False,
                )
            ).inserted_primary_key[0]
        )
        job_id = int(
            conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]
        )
        posting_id = int(
            insert_posting(conn,
                    company_id=company_id, provider_posting_id=f"p-{n}", job_id=job_id,
                    title="Backend Engineer", normalized_title="backend engineer",
                    url=f"https://example.test/j/{n}" if url is None else url,
                    locations_json=["Remote"], remote_policy="remote",
                    first_seen_at=now, last_seen_at=now, status="open",
                    consecutive_missing=0, content_hash=f"h-{n}", body_text=BODY,
                )
        )
        conn.execute(
            insert(tables.posting_versions).values(
                posting_id=posting_id, content_hash=f"h-{n}", body_text=BODY,
                captured_at=now, capture_reason="new",
            )
        )
    return posting_id


def _ready(data_dir: Path, count: int, *, urls: dict[int, str | None] | None = None) -> list[int]:
    from typer.testing import CliRunner

    from boardwatch.cli.app import app

    cli = CliRunner()
    urls = urls or {}
    ids = [_seed_posting(data_dir, n, url=urls.get(n)) for n in range(count)]
    assert cli.invoke(app, ["--data-dir", str(data_dir), "init"], input=runner_input).exit_code == 0
    assert cli.invoke(app, ["--data-dir", str(data_dir), "tailor", "init"]).exit_code == 0
    # T2: `tailor init` does not scaffold `resume_template.tex`, and `resolve_template` no longer
    # falls back to the bundled default for a real config dir missing it — so a pipeline run that
    # reaches tailoring/rendering needs one on disk, as a properly set-up user's config dir would.
    write_test_resume_template(load_settings(data_dir=data_dir).config_dir)
    return ids


def _prober(  # type: ignore[assignment]
    dead: set[int] = frozenset(),
    unknown: set[int] = frozenset(),
    redirected_gone: set[int] = frozenset(),
):
    def probe(posting_id: int, url: str) -> Liveness:
        if posting_id in dead:
            return Liveness(posting_id, "dead", "refetch_gone", "HTTP 404")
        if posting_id in redirected_gone:
            return Liveness(
                posting_id, "unknown", "refetch_gone_after_redirect", "HTTP 404 after 302"
            )
        if posting_id in unknown:
            return Liveness(posting_id, "unknown", "refetch_error", "ConnectTimeout")
        return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")
    return probe


def _pipeline(data_dir: Path, out_root: Path, top_n: int, prober=None):  # type: ignore[no-untyped-def]
    settings = load_settings(data_dir=data_dir)
    return run_pipeline(
        get_engine(data_dir),
        settings,
        console=Console(quiet=True),
        out_root=out_root,
        resume_path=settings.config_dir / "resume.yaml",
        skip_scan=True,
        top_n=top_n,
        liveness_prober=prober,
    )


def test_a_gone_after_redirect_result_is_SERVED_and_COUNTED(env: Path, tmp_path: Path) -> None:  # noqa: N802
    """Served is only half the requirement; counted is the other half.

    Forgiving a redirected gone-status is the right call (D-113) and it is also the one bucket
    that can disarm this gate with no other number moving. If an ATS starts fronting expired
    requisitions with `301 → 404`, every genuine gone posting lands here, `liveness_dead` sits at
    0 forever, and the run reports "N checked, 0 gone, N unknown" — identical to a run where
    every probe timed out. Gate P6's "0 dead postings" clause would read as MET while nothing
    was being detected. A separate counter is what makes that visible.
    """
    ids = _ready(env, 2)
    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(redirected_gone={ids[0]}))

    assert summary.fatal is None, summary.errors
    assert [lead.posting_id for lead in summary.tailored] == ids  # served, both of them
    assert summary.dead_lead_ids == []
    assert summary.liveness_dead == 0
    assert summary.liveness_gone_after_redirect == 1
    # A subset of `unknown`, never a fourth partition member — `alive` subtracts only the two.
    assert summary.liveness_unknown == 1


def test_the_artifact_carries_the_gone_after_redirect_count(env: Path, tmp_path: Path) -> None:
    """The counter has to survive into the artifact, which is where the gate is read from. A
    field on `RunSummary` that never reaches the funnel is a number nobody sees."""
    ids = _ready(env, 2)
    out_root = tmp_path / "apps"
    summary = _pipeline(env, out_root, top_n=2, prober=_prober(redirected_gone={ids[0]}))

    payload = json.loads(summary.funnel.json_path.read_text(encoding="utf-8"))
    assert payload["liveness"]["gone_after_redirect"] == 1
    assert payload["liveness"]["dead"] == 0


def test_a_dead_posting_never_reaches_the_lead_list(env: Path, tmp_path: Path) -> None:
    """Gate P6's remaining clause, stated as a test. Without the filter this posting is a
    perfectly ordinary lead and gets a résumé built for it."""
    ids = _ready(env, 2)
    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(dead={ids[0]}))

    assert summary.fatal is None, summary.errors
    assert [lead.posting_id for lead in summary.tailored] == [ids[1]]
    assert summary.dead_lead_ids == [ids[0]]
    assert summary.liveness_checked == 2
    assert summary.liveness_dead == 1


def test_an_unknown_outcome_still_reaches_the_lead_list(env: Path, tmp_path: Path) -> None:
    """Fail-open, at the level that matters. A timeout must cost a wasted résumé, never a
    missed job."""
    ids = _ready(env, 2)
    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(unknown={ids[0]}))

    assert summary.fatal is None, summary.errors
    assert {lead.posting_id for lead in summary.tailored} == set(ids)
    assert summary.dead_lead_ids == []
    assert summary.liveness_unknown == 1
    assert summary.liveness_dead == 0  # `unknown` must not be quietly counted as dead
    assert summary.liveness_checked == 2


def test_a_dead_posting_is_not_closed_by_ONE_probe(env: Path, tmp_path: Path) -> None:  # noqa: N802
    """A single 404 from a flaky CDN must not retire a requisition.

    Narrowed by D-325, and the narrowing is why this test now says ONE rather than never. These
    postings sit under `watched = 0` companies, so the measured-death sweep DOES reach them —
    but it mirrors `CLOSE_AFTER_MISSES = 2`, so one probe buys a strike and nothing else. The
    strike is asserted below rather than left implicit: a sweep that silently stopped counting
    would leave this test green with the mechanism dead.
    """
    ids = _ready(env, 1)
    _pipeline(env, tmp_path / "apps", top_n=1, prober=_prober(dead={ids[0]}))

    engine = get_engine(env)
    with engine.connect() as conn:
        row = conn.execute(
            select(
                tables.postings.c.status,
                tables.postings.c.closed_at,
                tables.postings.c.death_strikes,
            )
            .where(tables.postings.c.id == ids[0])
        ).one()
    assert row.status == "open"
    assert row.closed_at is None
    assert row.death_strikes == 1  # counted, and one short of the close (D-325)


def test_a_withheld_lead_is_not_recorded_seen(env: Path, tmp_path: Path) -> None:
    """The D-110 seam, applied to this filter: only a caller that DELIVERS a lead may consume
    the queue. A posting withheld as gone was delivered to nobody, so suppressing it for the
    seen TTL would hide it for a week on the strength of one failed fetch."""
    ids = _ready(env, 2)
    _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(dead={ids[0]}))

    engine = get_engine(env)
    with engine.connect() as conn:
        anchors = {
            int(row.id): int(row.job_id)
            for row in conn.execute(
                select(tables.postings.c.id, tables.postings.c.job_id)
                .where(tables.postings.c.id.in_(ids))
            ).all()
        }
        dispositions = load_dispositions(conn)

    assert anchors[ids[0]] not in dispositions
    assert dispositions[anchors[ids[1]]].disposition == "built"


def test_a_shortlist_that_is_entirely_dead_is_an_HONEST_empty_day(  # noqa: N802
    env: Path, tmp_path: Path
) -> None:
    """Liveness working perfectly must not read as the failure mode it exists to prevent.

    Both guards would otherwise fire: `every lead failed to tailor` counts a withheld posting as
    a render failure, and the zero-output guard cannot explain a run that judged new eligible
    postings and produced nothing.
    """
    ids = _ready(env, 2)
    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(dead=set(ids)))

    assert summary.fatal is None, summary.errors
    assert summary.tailored == []
    assert sorted(summary.dead_lead_ids) == sorted(ids)
    # And it is not silent: the reason is in `errors`, one line per withheld posting.
    assert sum("withheld as gone" in message for message in summary.errors) == 2


def test_the_zero_output_guard_still_fires_with_nothing_dead_and_nothing_handled() -> None:
    """The widening stays narrow. A run that can explain nothing must still fail."""
    assert _zero_output_guard(5) is not None
    assert _zero_output_guard(5, dead_this_run=5) is None  # explained by liveness
    assert _zero_output_guard(5, handled_this_run=5) is None  # explained by the ledger
    assert _zero_output_guard(5, applied_this_run=5) is None  # explained by applied state
    assert _zero_output_guard(0) is None  # no new eligible work at all


def test_a_day_where_every_candidate_was_already_applied_to_is_an_HONEST_empty_day(  # noqa: N802
    env: Path, tmp_path: Path
) -> None:
    """A regression this slice introduced and had to fix, not a new feature.

    Applied state is checked ahead of the ledger, so a job that is both applied-to and `built`
    moved OUT of `hidden_handled`. On a steady-state day — profile edited, whole corpus
    re-judged, every candidate already applied to — that re-armed the zero-output guard the
    `hidden_handled` clause had been added to disarm, and the daily driver would exit 1 with
    nothing wrong.
    """
    from boardwatch.store.applications import create_application  # noqa: PLC0415

    ids = _ready(env, 2)
    engine = get_engine(env)
    with engine.begin() as conn:
        for row in conn.execute(
            select(tables.postings.c.job_id).where(tables.postings.c.id.in_(ids))
        ).all():
            create_application(conn, job_id=int(row.job_id), status="applied")

    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober())

    assert summary.tailored == []
    assert summary.shortlist is not None
    assert summary.shortlist.hidden_applied == 2
    assert summary.shortlist.hidden_handled == 0  # the bucket the guard used to read
    assert summary.fatal is None, summary.fatal


def test_an_unprobed_run_reports_liveness_as_UNMEASURED_not_as_zero_dead(  # noqa: N802
    env: Path, tmp_path: Path
) -> None:
    """D-022/D-023: reporting the structurally-true 0 would assert a check nobody ran."""
    _ready(env, 1)
    summary = _pipeline(env, tmp_path / "apps", top_n=1, prober=None)

    assert summary.liveness_checked is None
    assert summary.liveness_dead is None
    assert summary.dead_lead_ids == []


def test_a_posting_with_no_url_is_served_without_being_probed(env: Path) -> None:
    """`postings.url` is nullable, so `check_leads` must not hand an empty string to the
    prober and must not treat the absence as evidence."""
    ids = _ready(env, 1, urls={0: ""})
    asked: list[int] = []

    def probe(posting_id: int, url: str) -> Liveness:
        asked.append(posting_id)
        return Liveness(posting_id, "dead", "refetch_gone", "HTTP 404")

    results = check_leads(get_engine(env), ids, prober=probe)

    assert asked == []
    assert results[ids[0]].verdict == "unknown"
    assert results[ids[0]].signal == "no_url"


def test_a_lead_whose_employer_page_is_live_is_not_withheld_for_its_closed_copy(env: Path) -> None:
    """The LinkedIn copy of a job closes while the employer still takes applications, and the
    owner applies on the employer's page."""
    ids = _ready(env, 2, urls={0: "https://copy.example.test/1", 1: "https://copy.example.test/2"})
    engine = get_engine(env)
    with engine.begin() as conn:
        record_application_destination(
            conn, posting_id=ids[0], url="https://employer.example.test/1",
            source_url="https://copy.example.test/1", evidence_ref="test", verified_at=utcnow(),
        )

    def probe(posting_id: int, url: str) -> Liveness:
        if "employer" in url:
            return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")
        return Liveness(posting_id, "dead", "linkedin_closed", "closed")

    results = check_leads(engine, ids, prober=probe)

    assert [results[pid].withholds for pid in ids] == [False, True]


def test_a_live_lead_is_delivered_with_the_page_that_opens_it(env: Path, tmp_path: Path) -> None:
    """The probe learns that a job's hosted page does not open. The working page is recorded, also
    over the same job's hosted page that an earlier step recorded, and never over another link."""
    ids = _ready(env, 3)
    hosted = {
        pid: f"https://jobs.ashbyhq.com/acme/00000000-0000-4000-8000-{pid:012d}" for pid in ids
    }
    verified = "https://employer.example.test/verified"
    engine = get_engine(env)
    with engine.begin() as conn:
        for pid, url in ((ids[1], hosted[ids[1]]), (ids[2], verified)):
            record_application_destination(
                conn, posting_id=pid, url=url, source_url=url,
                evidence_ref="test", verified_at=utcnow(),
            )

    def probe(posting_id: int, url: str) -> Liveness:
        return Liveness(
            posting_id, "alive", "refetch_ok", "HTTP 200",
            apply_url=f"{hosted[posting_id]}?embed=js",
        )

    summary = _pipeline(env, tmp_path / "apps", top_n=3, prober=probe)

    with engine.connect() as conn:
        stored = {row.posting_id: row.url for row in conn.execute(
            select(tables.application_destinations)
        )}
    working = {pid: f"{hosted[pid]}?embed=js" for pid in ids[:2]}
    assert stored == {**working, ids[2]: verified}
    assert summary.relinked_urls == working
    assert summary.dead_lead_ids == []


def test_the_funnel_artifact_still_RECONCILES_when_a_lead_is_withheld(  # noqa: N802
    env: Path, tmp_path: Path
) -> None:
    """The defect a reviewer caught by RUNNING this rather than reading it.

    The tailor stage enters at `shortlist.shortlisted` and advanced at `tailored`, and its only
    drop was `tailor_failed`. A withheld lead left a gap in a stage that is deliberately NOT
    `derived`, so the artifact came out stamped DOES NOT RECONCILE — meaning liveness doing its
    job would have broken Gate P0's "three consecutive runs that reconcile to 100%" clause. The
    feature working correctly must not destroy the accounting signal.
    """
    import json  # noqa: PLC0415

    ids = _ready(env, 2)
    out_root = tmp_path / "apps"
    summary = _pipeline(env, out_root, top_n=2, prober=_prober(dead={ids[0]}))

    assert summary.funnel is not None, summary.errors
    payload = json.loads(summary.funnel.json_path.read_text())
    tailor = next(stage for stage in payload["stages"] if stage["name"] == "tailor")
    withheld = next(
        drop for drop in tailor["drops"] if drop["reason"] == "withheld_not_live"
    )

    assert withheld["count"] == 1
    assert tailor["reconciled"] is True
    assert payload["reconciles"] is True


@pytest.mark.usefixtures("no_real_sleep")
def test_the_run_COMMAND_actually_wires_a_prober_in(env: Path, tmp_path: Path) -> None:  # noqa: N802
    """The one thing that makes liveness run in production, and every other test bypasses it by
    calling `run_pipeline` directly. Flipping `--check-liveness`'s default, or passing `None`
    where the prober is built, would ship liveness dead on arrival with the suite green."""
    from typer.testing import CliRunner  # noqa: PLC0415

    import boardwatch.cli.run_cmd as run_cmd  # noqa: PLC0415
    from boardwatch.cli.app import app  # noqa: PLC0415

    _ready(env, 1)
    seen: list[object] = []
    original = run_cmd.run_pipeline

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        seen.append(kwargs.get("liveness_prober"))
        return original(*args, **kwargs)  # type: ignore[arg-type]

    run_cmd.run_pipeline = spy  # type: ignore[assignment]
    try:
        CliRunner().invoke(
            app, ["--data-dir", str(env), "run", "--no-scan", "--out", str(tmp_path / "a")]
        )
        CliRunner().invoke(
            app,
            ["--data-dir", str(env), "run", "--no-scan", "--no-check-liveness",
             "--out", str(tmp_path / "b")],
        )
    finally:
        run_cmd.run_pipeline = original  # type: ignore[assignment]

    assert len(seen) == 2
    assert callable(seen[0]), "the default must probe"
    assert seen[1] is None, "--no-check-liveness must report unmeasured, not probe"


def test_the_operator_summary_line_names_both_new_buckets(env: Path) -> None:
    """`_shortlist_line` is the operator's one line, and it had no test at all. A bucket that
    explains an empty day but is missing from it prints counts that visibly fail to reconcile —
    the silent empty day in a new costume, which is the comment's own words."""
    from boardwatch.cli.run_cmd import _shortlist_line  # noqa: PLC0415
    from boardwatch.pipeline.runner import PipelineSummary  # noqa: PLC0415
    from boardwatch.reports.run_funnel import ShortlistCounts  # noqa: PLC0415

    summary = PipelineSummary(run_id=1)
    summary.shortlist = ShortlistCounts(
        considered=9, shortlisted=1, hidden_applied=3,
        hidden_over_seniority=4, uncertain_band=2,
    )
    summary.dead_lead_ids = [7, 8]

    line = _shortlist_line(summary)

    assert "3 already applied" in line
    assert "2 withheld as gone" in line
    # D-246. Nothing static catches a miss in this line — no stage identity covers it — so the
    # seniority drop and the gate's abstain rate are asserted here or nowhere. The abstain is
    # named even though it is not a drop: the keystone invariant wants it reported every run.
    assert "4 over seniority" in line
    assert "2 uncertain band" in line
    assert _shortlist_line(PipelineSummary(run_id=1)) == "ranker did not run"


def test_check_leads_writes_nothing(env: Path) -> None:
    """Stated as its own test because it is the invariant the whole module rests on."""
    ids = _ready(env, 2)
    engine = get_engine(env)

    def full_dump() -> dict[str, list[tuple[object, ...]]]:
        # Every row of every table, not just the three columns liveness would plausibly touch:
        # "writes nothing" is the module's load-bearing invariant, so the assertion is scoped to
        # the claim rather than to the columns the author happened to think of.
        with engine.connect() as conn:
            return {
                name: [tuple(row) for row in conn.execute(select(table)).all()]
                for name, table in sorted(tables.metadata.tables.items())
            }

    before = full_dump()
    check_leads(engine, ids, prober=_prober(dead=set(ids)))
    assert full_dump() == before


def test_a_blindness_alert_reaches_the_run_row(env: Path, tmp_path: Path) -> None:
    """The detector's WIRING, which its own unit tests cannot see.

    The verdict is stubbed rather than provoked, because provoking the real one needs a probed
    shortlist of ten — `LIVENESS_MIN_CHECKED` — and ten tailored leads to reach it, which is a
    minute of résumé builds to assert a call site. Stubbing keeps the three things the call site
    is actually responsible for: that it is called at all, that it is handed THIS run's counts
    rather than placeholders, and that a returned alert is made durable on the `runs` row —
    `_sync_queue` and everything around it run after `finish_run`, so `summary.errors` alone
    never reaches the store (D-287).

    Fails against a missing call site, against passing the wrong three counters, and against a
    version that appends to `summary.errors` without `append_run_error`.
    """
    ids = _ready(env, 2)
    seen: list[tuple[int | None, int | None, int | None]] = []

    def stub(checked: int | None, unknown: int | None, dead: int | None) -> str:
        seen.append((checked, unknown, dead))
        return "liveness: the prober may be blind"

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(runner_module, "check_liveness_blind", stub)
        summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(unknown=set(ids)))

    # `(checked, unknown, dead)` in that order, and every one of them real: both postings probed,
    # both unknown, none gone. A call site that swapped two arguments or passed a literal would
    # be invisible to an assertion that only checked the note.
    assert seen == [(2, 2, 0)]
    assert "liveness: the prober may be blind" in summary.errors
    with get_engine(env).connect() as conn:
        recorded = conn.execute(
            select(tables.runs.c.errors_json, tables.runs.c.status).where(
                tables.runs.c.id == summary.run_id
            )
        ).one()
    assert "liveness: the prober may be blind" in list(recorded.errors_json or [])
    # Non-fatal, and it must stay that way: the leads this run produced are real and the run
    # itself succeeded, so the alert may not move the outcome the heartbeat and the CLI read.
    assert summary.fatal is None, summary.errors
    assert recorded.status == "ok"
    assert {lead.posting_id for lead in summary.tailored} == set(ids)


def _budgeted_pipeline(data_dir: Path, out_root: Path, top_n: int, budget: int, prober):  # type: ignore[no-untyped-def]
    settings = load_settings(data_dir=data_dir).model_copy(update={"death_probe_budget": budget})
    return run_pipeline(
        get_engine(data_dir),
        settings,
        console=Console(quiet=True),
        out_root=out_root,
        resume_path=settings.config_dir / "resume.yaml",
        skip_scan=True,
        top_n=top_n,
        liveness_prober=prober,
    )


def _strikes(data_dir: Path, ids: list[int]) -> list[int]:
    with get_engine(data_dir).connect() as conn:
        rows = conn.execute(
            select(tables.postings.c.id, tables.postings.c.death_strikes).where(
                tables.postings.c.id.in_(ids)
            )
        ).all()
    return [int(row.death_strikes) for row in sorted(rows, key=lambda row: row.id)]


def test_the_shortlist_strikes_a_dead_lead_the_sweep_did_not_reach(
    env: Path, tmp_path: Path
) -> None:
    """D-665. A sweep budget of 1 leaves one row to the shortlist; neither takes two strikes."""
    ids = _ready(env, 2)
    summary = _budgeted_pipeline(env, tmp_path / "apps", 2, 1, _prober(dead=set(ids)))

    assert summary.fatal is None, summary.errors
    assert summary.liveness_struck == 1
    assert _strikes(env, ids) == [1, 1]
    payload = json.loads(summary.funnel.json_path.read_text(encoding="utf-8"))
    assert payload["liveness"]["struck"] == 1
    assert payload["liveness"]["closed"] == 0


def test_a_zero_budget_closes_nothing_by_probe(env: Path, tmp_path: Path) -> None:
    ids = _ready(env, 1)
    summary = _budgeted_pipeline(env, tmp_path / "apps", 1, 0, _prober(dead=set(ids)))

    assert summary.liveness_struck is None
    assert _strikes(env, ids) == [0]
    payload = json.loads(summary.funnel.json_path.read_text(encoding="utf-8"))
    assert payload["liveness"]["struck"] is None


def test_a_strike_fault_costs_the_strikes_and_not_the_run(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(runner_module, "strike_from_shortlist", explode)
    ids = _ready(env, 2)
    summary = _pipeline(env, tmp_path / "apps", top_n=2, prober=_prober(dead={ids[0]}))

    assert summary.fatal is None, summary.errors
    assert [lead.posting_id for lead in summary.tailored] == [ids[1]]
    assert summary.liveness_struck is None
    assert any("strikes failed" in error for error in summary.errors)
