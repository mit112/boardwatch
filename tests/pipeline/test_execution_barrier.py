"""Execution changes must withdraw work, without earning a disposition or render failure."""
from __future__ import annotations

import json
import socket
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine, event, insert, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.pipeline import runner
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.ledger_queries import record_disposition
from boardwatch.store.posting_blobs import insert_posting, posting_body, posting_raw
from boardwatch.store.queue_state import mark_job_reported, mark_job_skipped
from tests.pipeline.test_lane_split_before_tailor import _fake_ok, _seed_review_posting
from tests.pipeline.test_ledger_advances_the_queue import _ready
from tests.pipeline.test_pipeline_projection_leads import _projected_env, _SelectRunner


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Refuse external processes/network and non-temporary stores BEFORE exercising old code."""
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))

    def deny(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected external access")

    def local_store(dialect: object, record: object, args: list[object], kw: object) -> None:
        assert args and Path(str(args[0])).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())

    event.listen(Engine, "do_connect", local_store)
    monkeypatch.setattr(subprocess, "Popen", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr("boardwatch.reports.tailor._default_runner", _fake_ok)
    monkeypatch.setattr(runner, "default_compile_runner", lambda: _SelectRunner())
    try:
        yield tmp_path / "data"
    finally:
        event.remove(Engine, "do_connect", local_store)


def change(engine: Engine, pid: int, kind: str) -> None:
    with engine.begin() as conn:
        job = int(conn.execute(select(tables.postings.c.job_id).where(
            tables.postings.c.id == pid
        )).scalar_one())
        if kind == "skip":
            mark_job_skipped(conn, job_id=job, at=utcnow())
        elif kind == "report":
            mark_job_reported(conn, job_id=job, at=utcnow())
        elif kind == "applied_twin":
            copied = dict(conn.execute(select(
                tables.postings, posting_body().label("body_text"),
                posting_raw().label("raw_json"),
            ).where(tables.postings.c.id == pid)).mappings().one())
            # `insert_posting` derives these three from the body and the payload.
            for derived in ("id", "body_trimmed_len", "employment_type", "jobapps_employer_url"):
                copied.pop(derived)
            copied.update(job_id=int(conn.execute(insert(tables.jobs).values(
                created_at=utcnow())).inserted_primary_key[0]), status="closed",
                provider_posting_id=f"closed-twin-{pid}")
            insert_posting(conn, **copied)
            conn.execute(insert(tables.applications).values(
                job_id=copied["job_id"], attempt_no=1, status="applied", created_at=utcnow(),
                updated_at=utcnow(), submitted_at=utcnow(),
            ))
        elif kind == "applied":
            conn.execute(insert(tables.applications).values(
                job_id=job, attempt_no=1, status="applied", created_at=utcnow(),
                updated_at=utcnow(), submitted_at=utcnow(),
            ))
        elif kind == "verdict":
            from boardwatch.eligibility.catalog import load_rules
            from boardwatch.eligibility.facts import Policy
            from boardwatch.eligibility.final_gate import record_gate_verdict
            from boardwatch.eligibility.oracle import OracleVerdict
            from boardwatch.eligibility.preflight import current_judge_inputs
            from boardwatch.store.queries import current_posting_versions
            settings = load_settings()
            facts, band = current_judge_inputs(conn, settings)
            cv = current_posting_versions(conn, [pid])[pid]
            record_gate_verdict(
                conn, posting_version_id=cv.posting_version_id, jd_text=cv.body_text,
                facts=facts, policy=Policy(families={}), catalog=load_rules(settings.config_dir),
                verdict=OracleVerdict(label="1", decision="ineligible", reason="work_auth",
                                      evidence=cv.body_text, confidence="high"),
                model=settings.gate.model, effort=settings.gate.effort, target_band=band,
            )
        elif kind == "manual":
            from boardwatch.store.queue_state import mark_job_manual
            mark_job_manual(conn, job_id=job, at=utcnow())
        elif kind == "peer":
            conn.execute(update(tables.postings).where(tables.postings.c.status == "closed")
                         .values(status="open"))
        elif kind == "closed":
            conn.execute(update(tables.postings).where(tables.postings.c.id == pid)
                         .values(status="closed"))
        elif kind == "destination":
            conn.execute(update(tables.postings).where(tables.postings.c.id == pid)
                         .values(url="https://example.test/replaced"))
        elif kind == "version":
            conn.execute(insert(tables.posting_versions).values(
                posting_id=pid, content_hash="changed", body_text="New frozen JD",
                captured_at=utcnow(), capture_reason="revised",
            ))
        else:
            raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["skip", "report", "closed", "destination", "version", "applied", "verdict", "manual", "applied_twin", "unavailable", "peer"])
@pytest.mark.parametrize("top_n", [1, 2])
@pytest.mark.parametrize("project", [False, True])
def test_change_after_admission_never_delivers_or_consumes(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, project: bool, top_n: int
) -> None:
    ids = _ready(isolated, 2)
    if project:
        _projected_env(isolated)
    engine = get_engine(isolated)
    if kind == "applied_twin":
        with engine.begin() as conn:
            for pid in ids:
                conn.execute(update(tables.postings).where(tables.postings.c.id == pid)
                             .values(url=f"https://www.amazon.jobs/en/jobs/{pid}"))
    if kind == "peer":
        from boardwatch.core.posting_identity import compute_identities
        from boardwatch.store.identity_queries import load_identity_inputs, write_identities
        with engine.begin() as conn:
            conn.execute(update(tables.postings).where(tables.postings.c.id.in_(ids))
                         .values(locations_json=["Chicago, IL"], content_hash="identical-body"))
            company = conn.execute(select(tables.postings.c.company_id).where(
                tables.postings.c.id == ids[0])).scalar_one()
            conn.execute(update(tables.postings).where(tables.postings.c.id == ids[1])
                         .values(company_id=company, status="closed"))
            for raw in load_identity_inputs(conn, ids, open_only=False):
                write_identities(conn, raw.posting_id, compute_identities(raw), now=utcnow())
        ids = ids[:1]
    original = runner._lead_lanes
    changed = False

    def lanes(*args: Any, **kwargs: Any) -> Any:
        nonlocal changed
        result = original(*args, **kwargs)
        if not changed:
            changed = True
            if kind == "unavailable":
                def unavailable(*a: Any, **kw: Any) -> None:
                    raise OSError("synthetic unavailable read")
                monkeypatch.setattr(runner, "_execution_inputs", unavailable, raising=False)
            else:
                for lead in args[2]:
                    change(engine, lead.posting_id, kind)
        return result

    monkeypatch.setattr(runner, "_lead_lanes", lanes)
    settings = load_settings(data_dir=isolated)
    summary = runner.run_pipeline(
        engine, settings, out_root=tmp_path / "apps", queue_root=tmp_path / "queue",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=True, project=project,
        top_n=top_n,
    )
    assert not summary.tailored, "changed leads must never be delivered"
    assert summary.fatal is None, summary.fatal
    assert summary.tailor_failed == 0
    with engine.connect() as conn:
        assert conn.execute(select(tables.artifacts.c.id).where(
            tables.artifacts.c.run_id == summary.run_id,
            tables.artifacts.c.kind == "resume_tailored",
        )).all() == []
        assert conn.execute(select(tables.job_dispositions.c.disposition)).all() == []
    funnel = json.loads(summary.funnel.json_path.read_text())
    stages = {s["name"]: s for s in funnel["stages"]}
    stage = stages["projection" if project else "tailor"]
    assert any(d["reason"] == "execution_deferred" and d["count"] == min(top_n, len(ids)) for d in stage["drops"])


def test_projection_completion_does_not_bypass_second_barrier(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _ready(isolated, 2)
    _projected_env(isolated)
    engine = get_engine(isolated)
    original = runner.project_for_posting

    def project(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        change(engine, int(args[3]), "skip")
        return result

    monkeypatch.setattr(runner, "project_for_posting", project)
    settings = load_settings(data_dir=isolated)
    summary = runner.run_pipeline(
        engine, settings, out_root=tmp_path / "apps", queue_root=tmp_path / "queue",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=True, project=True,
    )
    assert summary.tailored == []
    assert summary.fatal is None, summary.fatal
    assert summary.tailor_failed == 0
    assert summary.funnel is not None
    stages = json.loads(summary.funnel.json_path.read_text())["stages"]
    assert all(s["reconciled"] is not False for s in stages)
    with engine.connect() as conn:
        assert conn.execute(select(tables.job_dispositions.c.disposition)).all() == []
        versions = select(tables.posting_versions.c.id).where(
            tables.posting_versions.c.posting_id.in_(ids))
        assert conn.execute(select(tables.artifacts.c.id).where(
            tables.artifacts.c.posting_version_id.in_(versions),
            tables.artifacts.c.kind == "resume_tailored",
        )).all() == []


def test_unchanged_apply_and_review_still_deliver(
    isolated: Path, tmp_path: Path
) -> None:
    apply = _ready(isolated, 1)[0]
    review = _seed_review_posting(isolated, slug="review-control")
    settings = load_settings(data_dir=isolated)
    summary = runner.run_pipeline(
        get_engine(isolated), settings, out_root=tmp_path / "apps",
        queue_root=tmp_path / "queue", resume_path=settings.config_dir / "resume.yaml",
        skip_scan=True,
    )
    assert summary.fatal is None, summary.fatal
    assert {p.posting_id for p in summary.tailored if p.pdf_built} == {apply}
    assert {p.posting_id for p in summary.tailored if p.pending_tailor} == {review}


def test_later_lead_is_withdrawn_while_first_build_runs(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event, Thread
    ids = _ready(isolated, 2)
    engine = get_engine(isolated)
    started, changed = Event(), Event()
    original = runner.run_tailor
    built: list[int] = []

    def build(*args: Any, **kwargs: Any) -> Any:
        built.append(int(args[2]))
        started.set()
        assert changed.wait(60)
        return original(*args, **kwargs)

    def withdraw() -> None:
        # A bound, not a pause: a loaded machine took over 5 s to reach the build (2026-12-24).
        assert started.wait(60)
        change(engine, next(pid for pid in ids if pid != built[0]), "skip")
        changed.set()

    monkeypatch.setattr(runner, "run_tailor", build)
    worker = Thread(target=withdraw)
    worker.start()
    settings = load_settings(data_dir=isolated)
    try:
        summary = runner.run_pipeline(
            engine, settings, out_root=tmp_path / "apps", queue_root=tmp_path / "queue",
            resume_path=settings.config_dir / "resume.yaml", skip_scan=True,
        )
    finally:
        worker.join(61)
    assert not worker.is_alive()
    assert {p.posting_id for p in summary.tailored} == {built[0]}
    assert len(built) == 1
    assert summary.fatal is None, summary.fatal


@pytest.mark.parametrize("destination", ["matching", "unsupported", "distinct"])
@pytest.mark.parametrize("boundary", ["projection", "tailor"])
def test_verified_destination_controls_execution_requisition_conflict(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    destination: str, boundary: str,
) -> None:
    from boardwatch.store.application_destinations import record_application_destination

    pid = _ready(isolated, 1)[0]
    _projected_env(isolated)
    engine = get_engine(isolated)
    source = "https://www.amazon.jobs/en/jobs/100"
    verified = {
        "matching": "https://www.amazon.jobs/en/jobs/200",
        "unsupported": "https://careers.example.test/search",
        "distinct": "https://www.amazon.jobs/en/jobs/300",
    }[destination]
    with engine.begin() as conn:
        conn.execute(update(tables.postings).where(tables.postings.c.id == pid)
                     .values(url=source))
        record_application_destination(
            conn, posting_id=pid, url=verified, source_url=source,
            evidence_ref="synthetic candidate", verified_at=utcnow(),
        )

    def apply_twin() -> None:
        change(engine, pid, "applied_twin")
        with engine.begin() as conn:
            twin = conn.execute(select(tables.postings.c.id).where(
                tables.postings.c.provider_posting_id == f"closed-twin-{pid}"
            )).scalar_one()
            record_application_destination(
                conn, posting_id=twin,
                url="https://www.amazon.jobs/en/jobs/200" if destination == "matching" else source,
                source_url=source, evidence_ref="synthetic applied twin", verified_at=utcnow(),
            )

    if boundary == "projection":
        original = runner._lead_lanes

        def lanes(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            apply_twin()
            return result

        monkeypatch.setattr(runner, "_lead_lanes", lanes)
    else:
        original_project = runner.project_for_posting

        def project(*args: Any, **kwargs: Any) -> Any:
            result = original_project(*args, **kwargs)
            apply_twin()
            return result

        monkeypatch.setattr(runner, "project_for_posting", project)
    settings = load_settings(data_dir=isolated)
    summary = runner.run_pipeline(
        engine, settings, out_root=tmp_path / "apps", queue_root=tmp_path / "queue",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=True, project=True,
    )
    assert summary.fatal is None, summary.fatal
    assert summary.tailor_failed == 0
    # Expectations follow the fixture requisitions, independently of the key parser.
    if destination == "matching":
        assert summary.tailored == []
        assert summary.execution_deferred_ids == [pid]
        with engine.connect() as conn:
            assert conn.execute(select(tables.job_dispositions.c.disposition)).all() == []
    else:
        assert {lead.posting_id for lead in summary.tailored if lead.pdf_built} == {pid}
        assert summary.execution_deferred_ids == []


# ---------------------------------------------------- a copy delivered while the run works (T573)
#
# The barrier reads each lead's rivals by the lead's own keys. These withdraw a lead by what
# happened to ANOTHER posting, which is the part a set kept over the loop would miss. The first one
# to do it for a job of a search site, whose copies have a rule of their own.

def _copy_of(
    engine: Engine, pid: int, *, provider: str, slug: str, places: list[str], title: str, url: str,
) -> int:
    """A copy of `pid`, with its text, under another company row. Shown by an earlier run, so it is
    not on this one's slate."""
    from boardwatch.core.posting_identity import compute_identities
    from boardwatch.store.identity_queries import load_identity_inputs, write_identities

    with engine.begin() as conn:
        text = conn.execute(select(posting_body()).where(tables.postings.c.id == pid)).scalar_one()
        company = int(conn.execute(insert(tables.companies).values(
            name="Acme0", provider=provider, slug=slug, source="user", watched=False,
        )).inserted_primary_key[0])
        job = int(conn.execute(insert(tables.jobs).values(
            created_at=utcnow())).inserted_primary_key[0])
        twin = insert_posting(
            conn, company_id=company, job_id=job, provider_posting_id=f"copy-{pid}", title=title,
            normalized_title=title.lower(), url=url, locations_json=places, remote_policy="onsite",
            first_seen_at=utcnow(), last_seen_at=utcnow(), status="open", consecutive_missing=0,
            content_hash="copy", body_text=text,
        )
        conn.execute(insert(tables.posting_versions).values(
            posting_id=twin, content_hash="copy", body_text=text, captured_at=utcnow(),
            capture_reason="new",
        ))
        record_disposition(conn, job, disposition="seen", reason="surfaced", now=utcnow(),
                           expires_at=utcnow() + timedelta(days=1))
        for raw in load_identity_inputs(conn, [twin], open_only=False):
            write_identities(conn, raw.posting_id, compute_identities(raw), now=utcnow())
    return twin


def _send(engine: Engine, pid: int) -> None:
    """Deliver a posting, as a second run or an earlier lead of this one does."""
    with engine.begin() as conn:
        version = conn.execute(select(tables.posting_versions.c.id).where(
            tables.posting_versions.c.posting_id == pid)).scalar_one()
        conn.execute(insert(tables.artifacts).values(
            posting_version_id=version, kind="resume_tailored", uri=f"/out/{pid}.tex",
            meta_json={}, created_at=utcnow(),
        ))


def _lane_lead(data_dir: Path, *, places: list[str], url: str) -> tuple[Engine, int]:
    """One lead found by a search site, not on an employer's board."""
    from boardwatch.core.posting_identity import compute_identities
    from boardwatch.store.identity_queries import load_identity_inputs, write_identities

    pid = _ready(data_dir, 1)[0]
    engine = get_engine(data_dir)
    with engine.begin() as conn:
        conn.execute(update(tables.companies).values(provider="linkedin"))
        conn.execute(update(tables.postings).values(locations_json=places, url=url))
        for raw in load_identity_inputs(conn, [pid], open_only=False):
            write_identities(conn, raw.posting_id, compute_identities(raw), now=utcnow())
    return engine, pid


CHICAGO, NOWHERE = ["Chicago, IL"], list[str]()
PLAIN, AMAZON = "https://example.test/lead", "https://www.amazon.jobs/en/jobs/100"
OTHER, OTHER_AMAZON = "https://example.test/copy", "https://www.amazon.jobs/de/jobs/100/a-title"


@pytest.mark.parametrize(
    ("known", "seam"),
    # The copy is found and sent after the first check, or known before it and sent before the
    # lead's turn, or while the lead's resume is projected.
    [(False, "_lead_lanes"), (True, "_lead_lanes"), (True, "project_for_posting")],
    ids=["new-before-turn", "known-before-turn", "known-in-projection"],
)
@pytest.mark.parametrize(
    ("places", "url", "copy", "sent_before", "withdrawn"),
    [
        # The delivered copy shares the lead's company, title and place: another search site's, then
        # the employer's own board's.
        (CHICAGO, PLAIN, ("indeed", CHICAGO, "Backend Engineer", OTHER), False, True),
        (CHICAGO, PLAIN, ("greenhouse", CHICAGO, "Backend Engineer", OTHER), False, True),
        # Of two copies delivered before, neither holds the other, but the employer's own does.
        (CHICAGO, PLAIN, ("indeed", CHICAGO, "Backend Engineer", OTHER), True, False),
        (CHICAGO, PLAIN, ("greenhouse", CHICAGO, "Backend Engineer", OTHER), True, True),
        # No place on one side: only the company, the title and the text say it is one job.
        (NOWHERE, PLAIN, ("indeed", CHICAGO, "Backend Engineer", OTHER), False, True),
        (CHICAGO, PLAIN, ("indeed", NOWHERE, "Backend Engineer", OTHER), False, True),
        # Nothing is spelled alike but the employer's requisition number.
        (CHICAGO, AMAZON, ("greenhouse", ["Reno, NV"], "Data Analyst", OTHER_AMAZON), False, True),
        # The controls: another place, another title, another requisition.
        (CHICAGO, PLAIN, ("indeed", ["Reno, NV"], "Backend Engineer", OTHER), False, False),
        (CHICAGO, PLAIN, ("indeed", CHICAGO, "Data Analyst", OTHER), False, False),
        (CHICAGO, AMAZON, ("greenhouse", ["Reno, NV"], "Data Analyst",
                           "https://www.amazon.jobs/en/jobs/1001"), False, False),
    ],
    ids=["search-site", "own-board", "sent-before-search-site", "sent-before-own-board",
         "lead-names-no-place", "copy-names-no-place", "requisition", "other-place", "other-title",
         "other-requisition"],
)
def test_a_copy_delivered_after_admission_withdraws_the_lead(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, places: list[str], url: str,
    copy: tuple[str, list[str], str, str], sent_before: bool, withdrawn: bool, known: bool,
    seam: str,
) -> None:
    engine, pid = _lane_lead(isolated, places=places, url=url)
    _projected_env(isolated)
    if sent_before:
        _send(engine, pid)
    provider, copy_places, title, copy_url = copy

    def find_the_copy() -> int:
        return _copy_of(engine, pid, provider=provider, slug="copy", places=copy_places,
                        title=title, url=copy_url)

    found = [find_the_copy()] if known else []
    original: Callable[..., Any] = getattr(runner, seam)

    def then_deliver(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        _send(engine, *(found or [find_the_copy()]))
        return result

    monkeypatch.setattr(runner, seam, then_deliver)
    settings = load_settings(data_dir=isolated)
    summary = runner.run_pipeline(
        engine, settings, out_root=tmp_path / "apps", queue_root=tmp_path / "queue",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=True, project=True,
    )
    assert summary.fatal is None, summary.fatal
    delivered = {lead.posting_id for lead in summary.tailored}
    assert (delivered, summary.execution_deferred_ids) == (
        (set(), [pid]) if withdrawn else ({pid}, [])
    )


def test_a_job_on_the_by_hand_list_is_not_withdrawn_for_its_requisition(isolated: Path) -> None:
    """The owner chose to apply to it, so a delivered copy of its requisition does not take it away."""
    engine, pid = _lane_lead(isolated, places=CHICAGO, url=AMAZON)
    _send(engine, _copy_of(engine, pid, provider="greenhouse", slug="copy", places=["Reno, NV"],
                           title="Data Analyst", url=OTHER_AMAZON))
    settings = load_settings(data_dir=isolated)
    lead = SimpleNamespace(posting_id=pid, title="Backend Engineer", company="Acme0")
    assert runner._execution_inputs(engine, settings, lead) is None
    change(engine, pid, "manual")
    assert runner._execution_inputs(engine, settings, lead) is not None


@pytest.mark.parametrize(
    ("url", "relative", "deliveries_read"),
    [(PLAIN, False, 0), (AMAZON, False, 1), (PLAIN, True, 3)],
    ids=["nobody-could-hold-it", "names-a-requisition", "shares-a-key"],
)
def test_the_barrier_reads_the_deliveries_only_where_one_could_hold_the_lead(
    isolated: Path, url: str, relative: bool, deliveries_read: int
) -> None:
    """What the barrier reads is what it costs, up to three times a lead (T573). For any lead of a
    search site it used to read every delivery on record four times each time."""
    engine, pid = _lane_lead(isolated, places=CHICAGO, url=url)
    if relative:
        _send(engine, _copy_of(engine, pid, provider="indeed", slug="copy", places=CHICAGO,
                               title="Backend Engineer", url=OTHER))
    asked: list[str] = []
    event.listen(engine, "before_cursor_execute",
                 lambda conn, cursor, statement, *rest: asked.append(statement))
    lead = SimpleNamespace(posting_id=pid, title="Backend Engineer", company="Acme0")

    current = runner._execution_inputs(engine, load_settings(data_dir=isolated), lead)

    assert (current is None) is relative
    history = [statement for statement in asked if "FROM artifacts" in statement]
    assert len(history) == deliveries_read
    # A lead's relatives narrow each read; only the requisition has no index to come from.
    assert all("posting_version_id IN" in statement for statement in history) is (url == PLAIN)
    assert not any("board_scans" in statement for statement in history)
