"""A lead released from review holds only a `.tex` stub; a full run renders its résumé.

The first run delivers for real, then `_stubify` turns that delivery into what a review-lane run
leaves behind: a stub artifact on a `built` job.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from sqlalchemy import select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.pipeline import runner
from boardwatch.reports.resume_gate import LeadArtifactError, RenderToolMissingError
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.queries import run_kind
from boardwatch.store.queue_state import mark_job_manual, mark_job_skipped
from boardwatch.store.run_funnel_queries import count_tailored_artifacts
from tests.pipeline.test_delivery_queue_hook import _ready


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(runner, "DEFAULT_QUEUE_ROOT", tmp_path / "queue")
    return tmp_path / "data"


def _run(data_dir: Path, tmp_path: Path, **kwargs: object) -> runner.PipelineSummary:
    settings = load_settings(data_dir=data_dir)
    return runner.run_pipeline(
        get_engine(data_dir),
        settings,
        console=Console(file=io.StringIO(), width=10_000),
        out_root=tmp_path / "apps",
        resume_path=settings.config_dir / "resume.yaml",
        skip_scan=True,
        top_n=5,
        **kwargs,  # type: ignore[arg-type]
    )


def _stubify(data_dir: Path) -> None:
    with get_engine(data_dir).begin() as conn:
        conn.execute(
            tables.artifacts.update()
            .where(tables.artifacts.c.kind == "resume_tailored")
            .values(meta_json={"pdf_uri": None, "pending_tailor": True})
        )


def _delivered(env: Path, tmp_path: Path, count: int = 1) -> int:
    """`count` leads delivered as stubs; the delivering run's id."""
    _ready(env, count)
    first = _run(env, tmp_path)
    assert len(first.tailored) == count, first.errors
    _stubify(env)
    return first.run_id


def _sweep(env: Path, tmp_path: Path, *, run_id: int, projection_ctx: object = None):
    settings = load_settings(data_dir=env)
    return runner._render_released_leads(
        get_engine(env),
        settings,
        Console(file=io.StringIO()),
        projection_ctx=projection_ctx,  # type: ignore[arg-type]
        resume_path=settings.config_dir / "resume.yaml",
        out_root=tmp_path / "apps",
        day_dir=tmp_path / "apps" / "day",
        run_id=run_id,
    )


def _escalated(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every alert the next run sends to the owner's monitor."""
    sent: list[str] = []
    monkeypatch.setattr(
        runner, "escalate_alerts", lambda run_id, alerts, **kwargs: sent.extend(alerts)
    )
    return sent


def _rows(env: Path, table: object) -> list[object]:
    with get_engine(env).connect() as conn:
        return list(conn.execute(select(table)).all())  # type: ignore[call-overload]


def _jobs(env: Path) -> list[tuple[int, int]]:
    with get_engine(env).connect() as conn:
        return [
            (int(r.id), int(r.job_id))
            for r in conn.execute(select(tables.postings).order_by(tables.postings.c.id))
        ]


def test_a_released_stub_is_rendered_and_reaches_its_folder(env: Path, tmp_path: Path) -> None:
    first_run = _delivered(env, tmp_path)
    ledger = _rows(env, tables.job_dispositions)

    second = _run(env, tmp_path)

    assert second.resume_sweep is not None, second.errors
    assert (second.resume_sweep.due, second.resume_sweep.rendered) == (1, 1), second.errors
    newest = _rows(env, tables.artifacts)
    newest = max((a for a in newest if a.kind == "resume_tailored"), key=lambda a: a.id)
    pdf = Path(newest.meta_json["pdf_uri"])
    assert pdf.is_file() and pdf.is_relative_to(tmp_path / "apps")
    assert list((tmp_path / "queue").glob("*/*.pdf")), "the queue folder holds the résumé"
    # The run's own numbers do not move: the render is another run's.
    assert second.tailored == []
    with get_engine(env).connect() as conn:
        assert count_tailored_artifacts(conn, second.run_id).rows == 0
        assert count_tailored_artifacts(conn, first_run).rows == 1
        kind = conn.execute(
            select(run_kind()).where(tables.runs.c.id == newest.run_id)
        ).scalar_one()
    assert newest.run_id != second.run_id and kind == "maintenance"
    assert _rows(env, tables.job_dispositions) == ledger
    assert second.funnel is not None
    block = json.loads(second.funnel.json_path.read_text())["resume_sweep"]
    assert block == {
        "instrumented": True, "due": 1, "rendered": 1, "failed": 0, "degraded": 0,
        "over_cap": 0, "pdf_missing_other": 0,
    }
    report = second.funnel.markdown_path.read_text(encoding="utf-8")
    assert "1 without a résumé · 1 rendered" in report


def test_an_apply_by_hand_stub_is_rendered(env: Path, tmp_path: Path) -> None:
    _delivered(env, tmp_path)
    ((_, job_id),) = _jobs(env)
    with get_engine(env).begin() as conn:
        mark_job_manual(conn, job_id=job_id, at=utcnow())
        # In the review lane, which does not matter for the list he applies from by hand.
        conn.execute(update(tables.postings).values(title="Account Executive"))

    second = _run(env, tmp_path)

    assert second.resume_sweep is not None
    assert second.resume_sweep.rendered == 1, second.errors


@pytest.mark.parametrize("change", [{"title": "Account Executive"}, {"status": "closed"}])
def test_a_review_lane_or_closed_stub_is_not_due(
    env: Path, tmp_path: Path, change: dict[str, str]
) -> None:
    _delivered(env, tmp_path)
    with get_engine(env).begin() as conn:
        conn.execute(update(tables.postings).values(**change))

    counts, _, _ = _sweep(env, tmp_path, run_id=-1)

    assert (counts.due, counts.rendered) == (0, 0)


def test_a_built_lead_and_this_runs_own_stub_are_not_due(env: Path, tmp_path: Path) -> None:
    _ready(env, 1)
    first = _run(env, tmp_path)
    runs = len(_rows(env, tables.runs))

    built, _, _ = _sweep(env, tmp_path, run_id=-1)
    assert (built.due, built.pdf_missing_other) == (0, 0)
    assert len(_rows(env, tables.runs)) == runs, "no maintenance run when nothing is due"

    # A PDF outside the applications root is one the page cannot open, and it is not a stub.
    moved, _, _ = _sweep(env, tmp_path / "elsewhere", run_id=-1)
    assert (moved.due, moved.pdf_missing_other) == (0, 1)

    _stubify(env)
    own, _, _ = _sweep(env, tmp_path, run_id=first.run_id)
    assert own.due == 0


def test_a_failed_lead_yields_to_an_untried_one(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delivered(env, tmp_path, count=2)
    monkeypatch.setattr(runner, "RESUME_SWEEP_CAP", 1)
    tried: list[int] = []

    def refuse(engine, settings, posting_id, **kwargs):  # type: ignore[no-untyped-def]
        tried.append(posting_id)
        raise LeadArtifactError("too long", tailored=None, untailored=None)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "run_tailor", refuse)

    first, failures, fault = _sweep(env, tmp_path, run_id=-1)
    _sweep(env, tmp_path, run_id=-1)

    assert (first.due, first.failed, first.over_cap) == (2, 1, 1)
    assert failures and f"posting {tried[0]}" in failures[0]
    assert fault is None
    assert sorted(tried) == [posting for posting, _ in _jobs(env)]


@pytest.mark.parametrize("newest", [0, 1])
def test_the_newest_delivery_is_rendered_first(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newest: int
) -> None:
    _delivered(env, tmp_path, count=2)
    posting_ids = [posting for posting, _ in _jobs(env)]
    with get_engine(env).begin() as conn:
        later = conn.execute(
            tables.runs.insert().values(started_at=utcnow(), boards_attempted=0)
        ).inserted_primary_key[0]
        versions = select(tables.posting_versions.c.id).where(
            tables.posting_versions.c.posting_id == posting_ids[newest]
        )
        conn.execute(
            update(tables.artifacts)
            .where(tables.artifacts.c.posting_version_id.in_(versions))
            .values(run_id=later)
        )
    tried: list[int] = []

    def tailor(engine, settings, posting_id, **kwargs):  # type: ignore[no-untyped-def]
        tried.append(posting_id)
        return SimpleNamespace(degraded=False)

    monkeypatch.setattr(runner, "run_tailor", tailor)

    _sweep(env, tmp_path, run_id=-1)

    assert tried == [posting_ids[newest], posting_ids[1 - newest]]


def test_one_lead_that_fails_is_recorded_and_does_not_page_the_owner(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep tries it again every night, so an alert would repeat for as long as it fails."""
    _delivered(env, tmp_path)
    ((posting_id, _),) = _jobs(env)
    sent = _escalated(monkeypatch)

    def refuse(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise LeadArtifactError("too long", tailored=None, untailored=None)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "run_tailor", refuse)

    second = _run(env, tmp_path)

    note = f"résumé sweep: posting {posting_id}: too long"
    assert second.resume_sweep is not None and second.resume_sweep.failed == 1
    assert note in second.errors
    recorded = {row.id: row.errors_json for row in _rows(env, tables.runs)}
    assert note in recorded[second.run_id]
    assert not [alert for alert in sent if "résumé sweep" in alert]


def test_a_missing_render_tool_stops_the_sweep_and_blames_no_lead(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delivered(env, tmp_path, count=2)
    tried: list[int] = []

    def missing(engine, settings, posting_id, **kwargs):  # type: ignore[no-untyped-def]
        tried.append(posting_id)
        raise RenderToolMissingError("tectonic not found")

    monkeypatch.setattr(runner, "run_tailor", missing)
    sent = _escalated(monkeypatch)

    second = _run(env, tmp_path)

    assert len(tried) == 1
    assert second.fatal is None
    assert any(error.startswith("résumé sweep: stopped") for error in second.errors)
    assert any(alert.startswith("résumé sweep: stopped") for alert in sent), "a fault is an alert"
    keys = [row.key for row in _rows(env, tables.app_state)]
    assert not [key for key in keys if key.startswith(runner.RESUME_SWEEP_FAILED_PREFIX)]


def test_a_lead_decided_after_selection_is_not_rendered(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delivered(env, tmp_path)
    ((_, job_id),) = _jobs(env)
    insert_run = runner.insert_run

    def skip_then_insert(engine):  # type: ignore[no-untyped-def]
        with engine.begin() as conn:
            mark_job_skipped(conn, job_id=job_id, at=utcnow())
        return insert_run(engine)

    monkeypatch.setattr(runner, "insert_run", skip_then_insert)
    monkeypatch.setattr(
        runner, "run_tailor", lambda *a, **k: pytest.fail("rendered a skipped lead")
    )

    counts, failures, fault = _sweep(env, tmp_path, run_id=-1)

    assert (counts.due, counts.rendered, counts.failed) == (1, 0, 0)
    assert (failures, fault) == ([], None)


def test_a_projected_run_renders_the_projected_document_with_its_lineage(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delivered(env, tmp_path)
    lineage = object()
    source = tmp_path / "projected.yaml"
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        runner,
        "project_for_posting",
        lambda *a, **k: SimpleNamespace(resume_path=source, lineage=lineage),
    )

    def tailor(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return SimpleNamespace(degraded=True)

    monkeypatch.setattr(runner, "run_tailor", tailor)

    counts, _, _ = _sweep(env, tmp_path, run_id=-1, projection_ctx=object())

    assert (seen["resume_path"], seen["source_lineage"]) == (source, lineage)
    assert (counts.rendered, counts.degraded) == (1, 1)


@pytest.mark.parametrize("kwargs", [{"fresh_hours": 1}, {"project": True}])
def test_a_fresh_or_failing_run_does_not_sweep(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object]
) -> None:
    _delivered(env, tmp_path)
    monkeypatch.setattr(
        runner, "_render_released_leads", lambda *a, **k: pytest.fail("swept")
    )

    second = _run(env, tmp_path, **kwargs)

    # `project=True` with no profile bundle is fatal.
    assert (second.fatal is not None) == ("project" in kwargs)
    assert second.resume_sweep is None
    assert not any("swept" in error for error in second.errors)


def test_the_stub_names_no_command(env: Path, tmp_path: Path) -> None:
    _ready(env, 1)
    ((posting_id, _),) = _jobs(env)
    posting = SimpleNamespace(
        posting_id=posting_id, company="Acme", title="t", why="", tier=1,
        score=SimpleNamespace(total=0.0),
    )
    with get_engine(env).begin() as conn:
        run_id = conn.execute(
            tables.runs.insert().values(started_at=utcnow(), boards_attempted=0)
        ).inserted_primary_key[0]
    runner._deliver_pending_review_lead(
        get_engine(env), posting, dest=tmp_path / "stub",  # type: ignore[arg-type]
        posting_version_id=None, run_id=run_id,
    )
    text = (tmp_path / "stub" / "resume.tex").read_text()
    assert "tailor run" not in text and "apply-by-hand" in text
