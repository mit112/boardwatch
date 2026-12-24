"""The read-only queue queries (design §6.1-§6.4).

A real schema on `tmp_path` with rows inserted directly — never the live store. Every test that
asserts an ABSENCE carries a control that asserts the presence it is the absence of: `[]` from a
function that returned `[]` for an unrelated reason is green for the wrong reason, and the
exclusion tests (applied, skipped) are exactly the shape where that happens.

Three of these defend a distinction the type system alone cannot:

- `posted_days is None` and `!= 0`. `0` is a measurement ("posted today"); the board publishing
  no date is not.
- `pdf_uri is None` with no exception when `meta_json` carries no `pdf_uri` key.
- `jd_body is None`, not `""`, when there is no current version.

`BOARDWATCH_CONFIG_DIR` is forced onto `tmp_path` because `delivered_unapplied` resolves the
eligibility identity through `load_settings()`. Without it the verdict assertions would be
computed against whatever `rules.yaml` override sits in the developer's own config directory.
"""

from __future__ import annotations

import ast
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Connection, Engine, insert, select, text

from boardwatch.core.host_class import classify_host
from boardwatch.core.settings import load_settings
from boardwatch.delivery.names import DRAIN_DIRS
from boardwatch.delivery.review_gate import CLOSED_DIR, REVIEW_DIR, LaneDecision
from boardwatch.eligibility import final_gate, preflight
from boardwatch.eligibility.audit import AuditRequirement
from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.engine import evaluate, write_evaluation
from boardwatch.eligibility.facts import Facts, Policy, WorkAuthFact, facts_payload
from boardwatch.eligibility.hashing import build_identity
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.eligibility.resolve import declared_fields
from boardwatch.pipeline import runner
from boardwatch.store import delivery_queries
from boardwatch.store.applications import create_application
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import (
    RequirementView,
    applied_rows,
    closed_job_ids,
    delivered_unapplied,
    leads_in_view,
    queue_detail,
    review_job_ids,
    revised_since_build_ids,
    standing_slate_keys,
)
from boardwatch.store.ledger_queries import record_disposition, reopen_jobs
from boardwatch.store.param_chunks import ID_CHUNK_SIZE
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import save_eligibility, save_profile
from boardwatch.store.queue_state import mark_job_skipped
from boardwatch.store.tables import (
    artifacts,
    board_scans,
    companies,
    jobs,
    posting_versions,
    runs,
)
from tests.conftest import as_engine_reads, write_bundled_role_taxonomy

NOW = datetime(2026, 8, 26, 12, 0, 0)

# A JD the bundled catalog has several families to say something about, so a written evaluation
# produces real requirement rows rather than an empty tuple.
JD = (
    "Bachelor's degree in Computer Science required. Must be a US citizen and hold an active "
    "security clearance. 8+ years of professional experience required."
)

# What `scan/apply.py` does to `postings.body_text` on a revision: it rewrites it in place. Any
# read that took the JD from there would return this instead of the frozen version body.
REWRITTEN = "this posting body was rewritten in place by a later scan"


@pytest.fixture(autouse=True)
def _scratch_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    # A software user (T184b): the lane reads the role gate from the user's taxonomy.
    write_bundled_role_taxonomy(tmp_path / "config")


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


# --------------------------------------------------------------------------------------- seeding


def _run(conn: Connection, started_at: datetime = NOW) -> int:
    return int(
        conn.execute(
            insert(runs).values(started_at=started_at, boards_attempted=0)
        ).inserted_primary_key[0]
    )


def _company(
    conn: Connection,
    slug: str,
    *,
    name: str = "Acme",
    provider: str = "greenhouse",
    tags: list[str] | None = None,
    source: str = "user",
    watched: bool = True,
    scans: tuple[str, ...] = ("complete",),
) -> int:
    """One company, plus the `board_scans` history that decides whether its board is enumerated.

    `scans` defaults to one `complete` row because that is what an ordinary enumerated board has,
    and it is what `_status` now requires before it will call an open posting `open` (T122).
    `scans=()` is a board that has never completed; `("partial",)` is one that has only ever
    failed part-way — the 16,510-posting live class.
    """
    company_id = int(
        conn.execute(
            insert(companies).values(
                name=name, provider=provider, slug=slug, source=source,
                watched=watched, tags_json=tags,
            )
        ).inserted_primary_key[0]
    )
    for status in scans:
        conn.execute(
            insert(board_scans).values(
                run_id=_run(conn), company_id=company_id, started_at=NOW, finished_at=NOW,
                status=status, postings_listed=1,
            )
        )
    return company_id


def _job(conn: Connection) -> int:
    return int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])


def _posting(
    conn: Connection,
    *,
    company_id: int,
    job_id: int,
    key: str,
    status: str = "open",
    posted_at: datetime | None = NOW - timedelta(days=4),
    locations: list[str] | None = None,
    remote_policy: str = "remote",
    url: str | None = "https://boards.test/apply",
    body: str = JD,
) -> int:
    return int(
        insert_posting(conn,
                company_id=company_id, job_id=job_id, provider_posting_id=key,
                title="Software Engineer", normalized_title="software engineer", url=url,
                locations_json=["Boston, MA"] if locations is None else locations,
                remote_policy=remote_policy, posted_at=posted_at, first_seen_at=NOW,
                last_seen_at=NOW, status=status,
                closed_at=NOW if status == "closed" else None,
                consecutive_missing=0, content_hash=f"hash-{key}", body_text=body,
            )
    )


def _version(
    conn: Connection,
    *,
    posting_id: int,
    body: str = JD,
    captured_at: datetime = NOW,
    capture_reason: str = "new",
) -> int:
    return int(
        conn.execute(
            insert(posting_versions).values(
                # `int(...timestamp())`, NOT `{captured_at:%s}`: `%s` is a glibc/BSD
                # strftime extension and Windows raises `ValueError: Invalid format
                # string` on it, which took 46 tests in this file red on the nightly.
                posting_id=posting_id,
                content_hash=f"v-{posting_id}-{int(captured_at.timestamp())}",
                body_text=body, captured_at=captured_at, run_id=None,
                capture_reason=capture_reason,
            )
        ).inserted_primary_key[0]
    )


def _artifact(
    conn: Connection,
    *,
    version_id: int,
    run_id: int | None = None,
    created_at: datetime = NOW,
    meta: dict[str, object] | None = None,
    uri: str = "/out/2026-08-26/acme/tailored-1.typ",
) -> int:
    return int(
        conn.execute(
            insert(artifacts).values(
                posting_version_id=version_id, kind="resume_tailored", uri=uri,
                generator="boardwatch.tailor", media_type="text/x-tex",
                meta_json={"pdf_uri": "/out/2026-08-26/acme/tailored-1.pdf"}
                if meta is None
                else meta,
                created_at=created_at, run_id=run_id,
            )
        ).inserted_primary_key[0]
    )


def _deliver(
    conn: Connection,
    key: str,
    *,
    job_id: int | None = None,
    status: str = "open",
    posted_at: datetime | None = NOW - timedelta(days=4),
    locations: list[str] | None = None,
    remote_policy: str = "remote",
    tags: list[str] | None = None,
    meta: dict[str, object] | None = None,
    delivered_at: datetime = NOW,
    run_id: int | None = None,
    posting_body: str = JD,
    version_body: str = JD,
    source: str = "user",
    watched: bool = True,
    provider: str = "greenhouse",
    url: str | None = "https://boards.test/apply",
    scans: tuple[str, ...] = ("complete",),
) -> tuple[int, int]:
    """One delivered lead — company, job, posting, frozen version, tailored artifact.

    Returns `(posting_id, job_id)`. Pass an existing `job_id` to make two postings siblings of
    one canonical job, which is the population deduplication has to collapse.
    """
    company_id = _company(
        conn, f"acme-{key}", provider=provider, tags=tags, source=source, watched=watched,
        scans=scans,
    )
    job = _job(conn) if job_id is None else job_id
    posting_id = _posting(
        conn, company_id=company_id, job_id=job, key=key, status=status,
        posted_at=posted_at, locations=locations, remote_policy=remote_policy,
        url=url, body=posting_body,
    )
    version_id = _version(conn, posting_id=posting_id, body=version_body)
    _artifact(
        conn, version_id=version_id, run_id=run_id, created_at=delivered_at,
        meta=meta, uri=f"/out/2026-08-26/{key}/tailored-{posting_id}.typ",
    )
    return posting_id, job


def _write_evaluation(conn: Connection, posting_id: int, version_id: int, body: str) -> str:
    """A real deterministic evaluation under the live profile's identity. Returns its verdict.

    Goes through `evaluate` + `write_evaluation` rather than hand-inserting the ledger rows so
    the identity really is the one `current_identity` recomputes from the stored profile — a
    hand-written `profile_hash` would make the read pass against any implementation that also
    hand-wrote the same constant.
    """
    catalog = load_rules(load_settings().config_dir)
    facts = as_engine_reads(Facts(), load_settings().config_dir)
    result = evaluate(body, facts, Policy(), catalog)
    identity = build_identity(
        posting_version_id=version_id, facts=facts, policy=Policy(), catalog=catalog,
        declared_fields=declared_fields(),
    )
    write_evaluation(
        conn, posting_version_id=version_id, identity=identity, result=result
    )
    return result.verdict


def _save_profile(conn: Connection) -> None:
    save_profile(
        conn, text="resume", target_titles=["software engineer"], exclude_titles=[],
        locations=["Boston, MA"], remote_only=False, skills=["python"],
        taxonomy_version="v1", resume_max_pages=1,
    )


#: A JD the "work_auth" family can quote, for the FINAL-GATE verdicts written below.
GATE_JD = "This position requires an active Top Secret security clearance."
GATE_EVIDENCE = "requires an active Top Secret security clearance"


def _write_gate_verdict(
    conn: Connection, posting_id: int, version_id: int, *, decision: str
) -> None:
    """One FINAL-GATE verdict against `posting_id`'s current version, the same shape the daily
    stage writes (`final_gate.record_gate_verdict`), under the LIVE identity's facts/policy/model
    so `current_gate_verdicts`' match on `(posting_version_id, facts_key, model, engine_version)`
    finds it."""
    settings = load_settings()
    catalog = load_rules(settings.config_dir)
    final_gate.record_gate_verdict(
        conn,
        posting_version_id=version_id,
        jd_text=GATE_JD,
        facts=as_engine_reads(Facts(), settings.config_dir),
        policy=Policy(),
        catalog=catalog,
        verdict=OracleVerdict(
            label=str(posting_id), decision=decision, reason="work_auth",
            evidence=GATE_EVIDENCE, confidence="high",
        ),
        model=settings.gate.model,
        target_band="any",
    )


# ------------------------------------------------------------------------------- deduplication


def test_two_postings_of_one_job_collapse_to_the_most_recent_delivery(engine: Engine) -> None:
    """Dedup keys on the canonical job, not the posting (design §6.1: 227 postings in 100
    multi-posting groups live). An implementation deduping by posting returns two rows."""
    with engine.begin() as conn:
        older, job = _deliver(conn, "older", delivered_at=NOW - timedelta(days=2))
        newer, _ = _deliver(conn, "newer", job_id=job, delivered_at=NOW)
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
    assert [(row.posting_id, row.job_id) for row in rows] == [(newer, job)]
    assert older not in {row.posting_id for row in rows}


@pytest.mark.parametrize(
    ("watched", "expected_status"),
    [(True, "open"), (False, "unverifiable")],
    ids=["open", "unverifiable"],
)
def test_a_live_posting_outranks_a_later_delivered_closed_sibling(
    engine: Engine, watched: bool, expected_status: str
) -> None:
    """Liveness decides a canonical job's offered posting; delivery recency only breaks its ties.

    The failure this pins is a measured lost delivery, not a hypothetical: eBay job 35249 held an
    open Workday requisition delivered at run 73 and a dead lane copy of the same job delivered at
    run 137. Recency alone handed the job to the dead copy, `closed_job_ids` therefore reported
    the JOB closed, and `reconcile_queue` filed a live lead under `_closed`, where nothing offers
    it again.

    A one-posting-per-job fixture cannot reach this, which is the same premise-bounding that let
    D-430's conflict survive five runs — the sibling is the whole mechanism.

    The `unverifiable` arm is not decoration, and it is the only thing that catches the inverted
    predicate: a rule asking `!= "open"` of the rendered status passes the first arm and then
    buries a posting on a board nothing enumerates, which is live work held back by a fault that
    is entirely ours (D-324). Confirmed by mutation, both ways round.
    """
    with engine.begin() as conn:
        live, job = _deliver(
            conn, "live", delivered_at=NOW - timedelta(days=2), watched=watched
        )
        dead, _ = _deliver(conn, "dead", job_id=job, status="closed", delivered_at=NOW)
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
        closed = closed_job_ids(conn)
    assert [(row.posting_id, row.status) for row in rows] == [(live, expected_status)]
    assert dead not in {row.posting_id for row in rows}
    assert not rows[0].closed
    assert job not in closed


def test_a_job_whose_delivered_postings_are_all_closed_is_still_reported_closed(
    engine: Engine,
) -> None:
    """The control for the test above, and it fails against two different wrong rules.

    Without it, `job not in closed_job_ids` there is satisfied by a `closed_job_ids` that reports
    nothing at all. And `[(live, ...)]` there is satisfied by a rule that simply prefers the
    OLDEST delivery — which this one catches, because with no live posting to prefer the winner
    must still be the most recently delivered.
    """
    with engine.begin() as conn:
        older, job = _deliver(
            conn, "older", status="closed", delivered_at=NOW - timedelta(days=2)
        )
        newer, _ = _deliver(conn, "newer", job_id=job, status="closed", delivered_at=NOW)
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
        closed = closed_job_ids(conn)
    assert [row.posting_id for row in rows] == [newer]
    assert older not in {row.posting_id for row in rows}
    assert closed == {job}


def test_an_applied_job_removes_every_sibling_posting(engine: Engine) -> None:
    """`applications` keys on the job, so applying to one posting must retire its siblings.

    The control run (before the application) is what makes the empty result mean something.
    """
    with engine.begin() as conn:
        _, job = _deliver(conn, "one", delivered_at=NOW - timedelta(days=1))
        second, _ = _deliver(conn, "two", job_id=job, delivered_at=NOW)
        _deliver(conn, "other", delivered_at=NOW)
    with engine.connect() as conn:
        before = delivered_unapplied(conn, skipped=set())
    assert second in {row.posting_id for row in before}

    with engine.begin() as conn:
        create_application(conn, job_id=job, status="applied", source="test")
    with engine.connect() as conn:
        after = delivered_unapplied(conn, skipped=set())
    assert job not in {row.job_id for row in after}
    assert len(after) == len(before) - 1


def test_a_skipped_job_is_absent(engine: Engine) -> None:
    with engine.begin() as conn:
        _, job = _deliver(conn, "skipme")
        _deliver(conn, "keepme")
    with engine.connect() as conn:
        assert len(delivered_unapplied(conn, skipped=set())) == 2
        rows = delivered_unapplied(conn, skipped={job})
    assert [row.job_id for row in rows] != []
    assert job not in {row.job_id for row in rows}


def test_two_runs_delivering_the_same_posting_yield_one_row_with_the_later_run(
    engine: Engine,
) -> None:
    """One posting, two tailored artifacts from two runs. The later delivery wins.

    Fails against an implementation that keeps the first row it sees, and against one that
    returns a row per artifact.
    """
    with engine.begin() as conn:
        company_id = _company(conn, "acme")
        job = _job(conn)
        posting_id = _posting(conn, company_id=company_id, job_id=job, key="p1")
        version_id = _version(conn, posting_id=posting_id)
        first_run = _run(conn, NOW - timedelta(days=1))
        later_run = _run(conn, NOW)
        _artifact(
            conn, version_id=version_id, run_id=first_run,
            created_at=NOW - timedelta(days=1), uri="/out/old/tailored-1.typ",
        )
        _artifact(conn, version_id=version_id, run_id=later_run, created_at=NOW)
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, posting_id)
    assert len(rows) == 1
    assert rows[0].delivered_run_id == later_run
    assert rows[0].tex_uri == "/out/2026-08-26/acme/tailored-1.typ"
    # The detail resolves the same delivery, so the PDF the pane offers is the one the row
    # names. Fails against an implementation that takes the posting's FIRST tailored artifact.
    assert detail is not None
    assert detail.row.delivered_run_id == later_run


# ------------------------------------------------------------------------------------- the row


def test_a_posting_with_no_posted_at_has_no_age_and_not_zero(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`—`, never `0d`. A dated control sits beside it so the None is not simply "never set".

    The clock is FROZEN to `NOW`, because `posted_days` is the one field here derived from the
    wall clock rather than read back from the row. Seeding `NOW - 4 days` and asserting `4`
    against a live `utcnow()` was not a flake but a dated time bomb: it held only while real
    UTC stayed under five days from 2026-08-22 12:00, went permanently red at 2026-08-27 12:00
    UTC, and drifted a further day every day after. Patch the CONSUMER binding -- the module
    under test imported `utcnow` by value, so patching `core.clock` would not be seen.
    """
    monkeypatch.setattr(delivery_queries, "utcnow", lambda: NOW)
    with engine.begin() as conn:
        undated, _ = _deliver(conn, "undated", posted_at=None)
        dated, _ = _deliver(conn, "dated", posted_at=NOW - timedelta(days=4))
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[undated].posted_days is None
    assert by_posting[undated].posted_days != 0
    assert by_posting[dated].posted_days == 4
    # first_seen is a DIFFERENT quantity and is returned whether or not posted_at exists.
    assert by_posting[undated].first_seen == NOW
    assert by_posting[dated].first_seen == NOW


def test_an_offset_carrying_posted_at_is_aged_as_utc(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store mixes naive-UTC and offset-carrying text. 17:00+05:00 is four days before `NOW`
    (12:00 UTC); read as local it would be three, and aware minus naive raises."""
    monkeypatch.setattr(delivery_queries, "utcnow", lambda: NOW)
    with engine.begin() as conn:
        dated, _ = _deliver(conn, "offset")
        conn.execute(
            text("UPDATE postings SET posted_at = :at WHERE id = :id"),
            {"at": "2026-08-22T17:00:00+05:00", "id": dated},
        )
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[dated].posted_days == 4


def test_a_closed_posting_with_a_tailored_resume_is_still_returned(engine: Engine) -> None:
    """35 such postings exist live. Labelling is the design; draining is deferred (§12.1)."""
    with engine.begin() as conn:
        closed, _ = _deliver(conn, "closed", status="closed")
        open_id, _ = _deliver(conn, "open")
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[closed].status == "closed"
    assert by_posting[open_id].status == "open"


def test_an_open_posting_nobody_enumerates_reads_as_unverifiable(engine: Engine) -> None:
    """`open` on an unwatched company is an assertion the store cannot make (D-314).

    Nothing enumerates that board, so the posting was never measured as still listed; it was
    merely never contradicted. The watched control sits beside it so `unverifiable` cannot be
    green for an implementation that relabels every row.
    """
    with engine.begin() as conn:
        unwatched, _ = _deliver(conn, "lane", source="lane", watched=False)
        watched, _ = _deliver(conn, "watched", source="registry", watched=True)
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[unwatched].status == "unverifiable"
    assert by_posting[watched].status == "open"


def test_an_unwatched_company_that_is_no_lane_is_unverifiable_too(engine: Engine) -> None:
    """The discriminating case: 274 of the 722 affected rows live on `source='user'` companies,
    and 23 `source='lane'` postings sit on companies that ARE watched (measured 2026-08-27).

    A predicate keyed on `source='lane'` is therefore wrong in both directions, so both
    directions are asserted here: an unwatched non-lane company is unverifiable, and a lane
    posting on a watched company is a genuine `open`.
    """
    with engine.begin() as conn:
        user_unwatched, _ = _deliver(conn, "user-off", source="user", watched=False)
        lane_watched, _ = _deliver(conn, "lane-on", source="lane", watched=True)
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[user_unwatched].status == "unverifiable"
    assert by_posting[lane_watched].status == "open"


def test_a_closed_posting_is_never_relabelled_unverifiable(engine: Engine) -> None:
    """`closed` is only ever written by `_process_missing` off a `complete` snapshot, so it is
    always a real measurement — including on the 51 closed postings whose company has since
    been unwatched. Only the `open` claim is unsupported.
    """
    with engine.begin() as conn:
        closed_unwatched, _ = _deliver(
            conn, "closed-off", status="closed", source="user", watched=False
        )
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[closed_unwatched].status == "closed"


def test_a_watched_board_that_never_completes_a_scan_is_unverifiable_too(engine: Engine) -> None:
    """`companies.watched` means CONFIGURED for scans, not ENUMERATED (T122).

    Absence closure runs only under a `complete` snapshot (`scan/apply.py::apply_board` calls
    `_process_missing` for those alone), so a watched board whose scans never reach `complete`
    can no more produce a `closed` than an unwatched one can. Its open postings were never
    measured as still listed either. Measured live 2026-09-20: 16,510 open postings on 8 such
    boards, 98% of them on four Workday/oraclehcm boards.

    The `complete` control beside it is what stops a predicate that flags every watched board
    from passing: without it, "always unverifiable" is green.
    """
    with engine.begin() as conn:
        partial_only, _ = _deliver(conn, "partial-only", watched=True, scans=("partial",))
        never_scanned, _ = _deliver(conn, "never-scanned", watched=True, scans=())
        completed, _ = _deliver(conn, "completed", watched=True, scans=("partial", "complete"))
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[partial_only].status == "unverifiable"
    assert by_posting[never_scanned].status == "unverifiable"
    assert by_posting[completed].status == "open"


def test_relabelling_a_never_complete_board_moves_no_lead_out_of_its_lane(
    engine: Engine,
) -> None:
    """T122 is a RENDERED-STATUS change and nothing else.

    `review_gate.classify` asks `status == "closed"`, never `!= "open"`, so an `unverifiable`
    lead stays the live work it is. Asserting the whole `LaneDecision` rather than the status
    string is the point: a diff that quietly drained these 16,510 postings would be
    indistinguishable from this one by any status assertion.
    """
    with engine.begin() as conn:
        _save_profile(conn)
        stranded, _ = _deliver(conn, "stranded", watched=True, scans=("partial",))
        enumerated, _ = _deliver(conn, "enumerated", watched=True, scans=("complete",))
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[stranded].status == "unverifiable", "premise: the label must be reached"
    assert by_posting[stranded].closed is False
    assert delivery_queries.lane_decision(by_posting[stranded]) == delivery_queries.lane_decision(
        by_posting[enumerated]
    )


def test_a_closed_posting_on_a_never_complete_board_still_reads_closed(engine: Engine) -> None:
    """`closed` is only ever written off a `complete` snapshot, so it is a real measurement
    wherever it is found — including on a board whose LATER history holds no complete scan.
    Only the `open` claim is unsupported, and T122 widens that claim's guard, not this one."""
    with engine.begin() as conn:
        closed_id, _ = _deliver(
            conn, "closed-partial", status="closed", watched=True, scans=("partial",)
        )
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[closed_id].status == "closed"


def test_queue_detail_reports_the_same_unverifiable_status_as_the_row(engine: Engine) -> None:
    """The pane and the list read one derivation. Two would eventually disagree."""
    with engine.begin() as conn:
        unwatched, _ = _deliver(conn, "lane", source="lane", watched=False)
        watched, _ = _deliver(conn, "watched", source="registry", watched=True)
    with engine.connect() as conn:
        unverifiable = queue_detail(conn, unwatched)
        verifiable = queue_detail(conn, watched)
    assert unverifiable is not None and unverifiable.row.status == "unverifiable"
    assert verifiable is not None and verifiable.row.status == "open"


def test_meta_without_a_pdf_uri_yields_none_and_does_not_raise(engine: Engine) -> None:
    """The `pdf_uri` key is legacy (D-058) and load-bearing; its ABSENCE is not an error."""
    with engine.begin() as conn:
        without, _ = _deliver(conn, "nopdf", meta={"typst_pdf_built": False})
        with_pdf, _ = _deliver(conn, "pdf", meta={"pdf_uri": "/out/x.pdf"})
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[without].pdf_uri is None
    assert by_posting[with_pdf].pdf_uri == "/out/x.pdf"


def test_an_unknown_remote_policy_reads_as_absent(engine: Engine) -> None:
    """`postings.remote_policy` is NOT NULL and defaults to 'unknown', which is the column
    saying nothing is known. No reader should have to know that sentinel."""
    with engine.begin() as conn:
        unknown, _ = _deliver(conn, "unknown", remote_policy="unknown")
        remote, _ = _deliver(conn, "remote", remote_policy="remote")
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[unknown].remote_policy is None
    assert by_posting[remote].remote_policy == "remote"


def test_target_flag_is_tri_state(engine: Engine) -> None:
    """No tags at all is None, never False: "we know nothing" and "we know it is not a target"
    are different claims, and the column has no writer in `src/` yet."""
    with engine.begin() as conn:
        untagged, _ = _deliver(conn, "untagged", tags=None)
        empty, _ = _deliver(conn, "empty", tags=[])
        tagged, _ = _deliver(conn, "tagged", tags=["target", "sponsor"])
        other, _ = _deliver(conn, "other", tags=["watchlist"])
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[untagged].target_flag is None
    # An empty list is the same claim as a NULL column, and neither is False.
    assert by_posting[empty].target_flag is None
    assert by_posting[tagged].target_flag is True
    assert by_posting[other].target_flag is False


def test_the_row_carries_the_apply_url_company_and_location(engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "fields")
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
    assert row.posting_id == posting_id
    assert row.company == "Acme"
    assert row.title == "Software Engineer"
    assert row.location == "Boston, MA"
    assert row.apply_url == "https://boards.test/apply"


def test_a_posting_naming_no_place_has_no_location(engine: Engine) -> None:
    """`None`, not `""`. An empty string renders as a value; an empty column is a gap, and the
    design's own rule is that a field which reads as a value it does not have is worse than an
    absent one."""
    with engine.begin() as conn:
        nowhere, _ = _deliver(conn, "nowhere", locations=[])
        somewhere, _ = _deliver(conn, "somewhere")
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[nowhere].location is None
    assert by_posting[nowhere].location != ""
    assert by_posting[somewhere].location == "Boston, MA"


def test_a_rows_provider_is_the_company_row_and_never_the_apply_urls_host(engine: Engine) -> None:
    """The ATS the posting SITS ON, read from `companies.provider`.

    The job-apps lane writes the EMPLOYER's own apply URL, so a lane row's host classifies
    exactly like an employer-board row's while the row itself is `jobapps` — the same fact
    `standing_board_cross_host_keys` turns on. A provider derived from the URL would report
    both rows below alike, so the identical-host control is what makes the difference
    attributable to the company row.
    """
    with engine.begin() as conn:
        lane, _ = _deliver(
            conn, "lane", provider="jobapps", url="https://boards.greenhouse.io/acme/jobs/1"
        )
        board, _ = _deliver(
            conn, "board", provider="greenhouse", url="https://boards.greenhouse.io/acme/jobs/2"
        )
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert classify_host(str(by_posting[lane].apply_url)) == "ats"
    assert classify_host(str(by_posting[board].apply_url)) == "ats"
    assert by_posting[lane].provider == "jobapps"
    assert by_posting[board].provider == "greenhouse"


# -------------------------------------------------------------------------------- the verdict


def test_a_posting_with_no_eligibility_evaluation_has_no_verdict(engine: Engine) -> None:
    with engine.begin() as conn:
        _save_profile(conn)
        _deliver(conn, "unjudged")
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
    assert row.verdict is None


def test_the_current_identitys_verdict_is_returned(engine: Engine) -> None:
    """The discriminator for the whole verdict column: an implementation that never wires it
    reports None here as well, and cannot tell this test from the one above."""
    with engine.begin() as conn:
        _save_profile(conn)
        judged, _ = _deliver(conn, "judged")
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == judged)
            ).one().id
        )
        expected = _write_evaluation(conn, judged, version_id, JD)
        _deliver(conn, "unjudged")
    assert expected in {"eligible", "ineligible", "uncertain"}
    with engine.connect() as conn:
        by_posting = {row.posting_id: row for row in delivered_unapplied(conn, skipped=set())}
    assert by_posting[judged].verdict == expected
    assert len([row for row in by_posting.values() if row.verdict is None]) == 1


# ------------------------------------------------------------------------- T171: one catalog load


def test_delivered_unapplied_loads_the_rules_catalog_exactly_once(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T171. `delivered_unapplied` needs the catalog for two reads under a profile: the identity
    (`current_identity`'s `rules_hash`) and the gate verdicts (`current_gate_verdicts`). Before
    the fix each loaded it separately -- red today at `calls == 2`, not 1: `current_identity`
    loaded it via `preflight.load_rules` to hash it, and the gate read loaded it again via
    `delivery_queries.load_rules` to pass to `current_gate_verdicts`, even though nothing
    invalidates reusing the first object for the second read.
    """
    with engine.begin() as conn:
        _save_profile(conn)
        _deliver(conn, "counted")

    calls = 0
    real_load_rules = load_rules

    def _counting_load_rules(config_dir: Path) -> RulesCatalog:
        nonlocal calls
        calls += 1
        return real_load_rules(config_dir)

    # Patched in BOTH modules' own namespaces: each imported `load_rules` with `from ... import`,
    # so each holds its own name bound to the original function object -- patching the source
    # module (`eligibility.catalog`) would miss calls made through either import.
    monkeypatch.setattr(delivery_queries, "load_rules", _counting_load_rules)
    monkeypatch.setattr(preflight, "load_rules", _counting_load_rules)
    with engine.connect() as conn:
        delivered_unapplied(conn, skipped=set())
    assert calls == 1


def test_delivered_unapplied_survives_a_malformed_rules_override_with_no_profile(
    engine: Engine, tmp_path: Path
) -> None:
    """T171's second defect. Before T161 added the gate read, a store with no profile never
    touched `rules.yaml` at all in this path (`current_verdicts` short-circuits on the None
    identity). The gate read's unconditional `load_rules(settings.config_dir)` changed that: with
    no profile there are still no facts, so `current_gate_verdicts` itself returns `{}` without
    ever consulting the catalog it was handed -- but the load ahead of it happened anyway and a
    malformed override raised. Red today: `boardwatch.eligibility.catalog.CatalogError:
    <override path>: 'families' must be a non-empty list`.
    """
    from boardwatch.eligibility.catalog import CatalogError  # noqa: PLC0415

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "rules.yaml").write_text("families: not-a-list\n", encoding="utf-8")
    with pytest.raises(CatalogError):
        load_rules(config_dir)  # the override really is malformed -- not a fixture-writing bug

    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "no_profile")
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
    assert [row.posting_id for row in rows] == [posting_id]
    assert rows[0].verdict is None
    assert rows[0].judge_verdict is None


def test_a_profiles_gate_verdict_is_unchanged_by_the_single_load_path(engine: Engine) -> None:
    """T171 control. Loading the catalog once and reusing it for both the identity read and the
    gate read must not move the value a WITH-profile call returns -- only the load COUNT (test
    above) and the no-profile behaviour (test above) may change. Exercises both readers T161
    keeps agreeing: the list row and the detail pane."""
    with engine.begin() as conn:
        _save_profile(conn)
        judged, _ = _deliver(conn, "judged")
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == judged)
            ).one().id
        )
        _write_gate_verdict(conn, judged, version_id, decision="ineligible")
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, judged)
    assert row.judge_verdict == "ineligible"
    assert detail is not None
    assert detail.row.judge_verdict == "ineligible"


# --------------------------------------------------------------------------------- the detail


def test_queue_detail_reads_the_frozen_version_body_never_the_posting_body(
    engine: Engine,
) -> None:
    """`scan/apply.py` rewrites `postings.body_text` in place, so a span stored against the
    frozen version garbles the instant it is sliced from the posting. Fails against an
    implementation reading `postings.body_text`."""
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "frozen", posting_body=REWRITTEN, version_body=JD)
    with engine.connect() as conn:
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.jd_body == JD
    assert detail.jd_body != REWRITTEN


def test_queue_detail_without_a_current_version_reports_an_absent_body(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`jd_body is None`, not `""`, and no exception.

    Forced rather than seeded on purpose: a tailored artifact reaches its posting only THROUGH
    `posting_versions`, and `postings_job_required_*` plus `PRAGMA foreign_keys=ON` make a
    delivered posting with no version row unreachable through well-formed data. The branch is
    still real — the two existing readers disagree about it (`audit.py` tolerates,
    `projection/posting.py` raises) — so the dependency is stubbed to produce the state.
    Fails against `versions[posting_id]` (KeyError) and against `... or ""`.
    """
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "noversion")
    monkeypatch.setattr(
        delivery_queries, "current_posting_versions", lambda _conn, _ids: {}
    )
    with engine.connect() as conn:
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.jd_body is None
    assert detail.jd_body != ""
    assert detail.row.posting_id == posting_id


def test_queue_detail_requirements_come_from_the_stored_audit(engine: Engine) -> None:
    """Reused from `load_audit`, spans and all — every quote is a slice of the frozen body."""
    with engine.begin() as conn:
        _save_profile(conn)
        posting_id, _ = _deliver(conn, "audited")
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == posting_id)
            ).one().id
        )
        expected = _write_evaluation(conn, posting_id, version_id, JD)
    with engine.connect() as conn:
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.row.verdict == expected
    assert detail.requirements
    assert all(isinstance(req, AuditRequirement) for req in detail.requirements)
    assert all(req.quote in JD for req in detail.requirements)
    # Not every rule quotes a span, but a JD naming a degree, a clearance and a year count
    # must produce at least one. Without this, all-empty quotes would satisfy `in JD`.
    assert any(req.quote for req in detail.requirements)


def test_queue_detail_names_the_board_that_produced_the_lead(engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "board")
    with engine.connect() as conn:
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.board_target == "greenhouse:acme-board"


def test_queue_detail_is_none_for_a_posting_that_was_never_delivered(engine: Engine) -> None:
    with engine.begin() as conn:
        company_id = _company(conn, "acme")
        job = _job(conn)
        posting_id = _posting(conn, company_id=company_id, job_id=job, key="p1")
        _version(conn, posting_id=posting_id)
    with engine.connect() as conn:
        assert queue_detail(conn, posting_id) is None
        assert queue_detail(conn, 999_999) is None


def test_queue_detail_still_answers_for_an_applied_lead(engine: Engine) -> None:
    """The queue offers an undo on "mark applied", so the detail of a lead that just left the
    list has to stay readable. `delivered_unapplied`'s exclusions are not `queue_detail`'s."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "applied")
        create_application(conn, job_id=job, status="applied", source="test")
    with engine.connect() as conn:
        assert delivered_unapplied(conn, skipped=set()) == []
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.row.posting_id == posting_id


# ------------------------------------------------------------------------------------ hygiene


def test_a_delivered_posting_with_no_canonical_job_is_dropped(engine: Engine) -> None:
    """`postings.job_id` NULL means the lead can be neither retired by an application nor
    marked applied, so it would sit in the queue forever. It is dropped, not shown.

    Reaching it needs the `postings_job_required_insert` trigger out of the way — which is
    exactly the population the guard is for: rows that predate `p0_jobs_anchor` installing it,
    or a hand-edited store. `PRAGMA foreign_keys` does not gate triggers, so the trigger is
    dropped for this one store and the control lead proves the query still returns anything.
    """
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER postings_job_required_insert"))
        company_id = _company(conn, "orphan")
        orphan = int(
            insert_posting(conn,
                    company_id=company_id, job_id=None, provider_posting_id="orphan",
                    title="Software Engineer", normalized_title="software engineer",
                    url=None, locations_json=["Boston, MA"], remote_policy="remote",
                    posted_at=NOW, first_seen_at=NOW, last_seen_at=NOW, status="open",
                    consecutive_missing=0, content_hash="orphan", body_text=JD,
                )
        )
        _artifact(conn, version_id=_version(conn, posting_id=orphan), uri="/out/orphan.typ")
        kept, _ = _deliver(conn, "kept")
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
        assert queue_detail(conn, orphan) is None
    assert [row.posting_id for row in rows] == [kept]


def test_the_seeded_rows_leave_no_dangling_foreign_key(engine: Engine) -> None:
    """`PRAGMA foreign_key_check` is empty. Alembic runs with FKs off, so a fixture can seed a
    dangling row and every later assertion would be about a state the scanner cannot produce."""
    with engine.begin() as conn:
        _save_profile(conn)
        _, job = _deliver(conn, "a", run_id=_run(conn))
        _deliver(conn, "b", job_id=job)
        _deliver(conn, "c", status="closed", posted_at=None)
        create_application(conn, job_id=job, status="applied", source="test")
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []


def test_the_verdict_of_a_lead_beyond_the_first_chunk_still_arrives(engine: Engine) -> None:
    """More delivered leads than `ID_CHUNK_SIZE`, with the only evaluated one placed LAST.

    `current_posting_versions` and `current_verdicts` both split their id list into 500-id
    statements and merge the pieces, and a merge that keeps only one chunk raises nothing — it
    silently loses the verdict. Rows tie on `delivered_at` here, so the order is artifact id
    descending and the FIRST lead seeded is the last one in the list, i.e. in the final chunk.
    A row-count assertion alone would pass against a dropped chunk, so the assertion is the
    verdict of that specific lead.
    """
    with engine.begin() as conn:
        _save_profile(conn)
        judged, _ = _deliver(conn, "judged")
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == judged)
            ).one().id
        )
        expected = _write_evaluation(conn, judged, version_id, JD)
        for index in range(ID_CHUNK_SIZE + 50):
            _deliver(conn, f"bulk-{index}")
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
    assert len(rows) == ID_CHUNK_SIZE + 51
    assert rows[-1].posting_id == judged
    assert rows[-1].verdict == expected


def test_the_module_binds_no_id_list_of_its_own() -> None:
    """No `.in_()` anywhere in the module.

    The delivered set is reached by a JOIN outward from `artifacts`, never by collecting posting
    ids and binding them — the shape that hit SQLite's 32,766 bound-parameter cap at six call
    sites on 2026-08-23 and killed every scheduled run from that day on. The two id lists this
    module does pass go to `current_posting_versions` and `current_verdicts`, which chunk
    internally; an `.in_()` written here would have no such protection.
    """
    source = Path(delivery_queries.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    assert "in_" not in calls


def test_the_applied_postings_read_is_driven_from_the_applications_not_a_postings_scan(
    engine: Engine,
) -> None:
    """The Applied page took ~106 s because SQLite chose to SCAN every posting (~687k rows) and
    probe `applications` per row. With no `sqlite_stat1` it has no estimate to prefer the other
    order, so the order has to be forced by the query's own shape.

    Read as the PLAN, because the result is identical either way — a test over rows cannot tell
    a 0.07 s read from a 106 s one. The presence assertion is the control for the absence: it
    proves the plan text was actually read and that the index the fix depends on is the one used.
    """
    select_ = delivery_queries._applied_postings_select()
    sql = str(select_.compile(engine, compile_kwargs={"literal_binds": True}))
    with engine.connect() as conn:
        plan = "\n".join(str(row[3]) for row in conn.execute(text(f"EXPLAIN QUERY PLAN {sql}")))
    assert "SEARCH postings USING INDEX ix_postings_job_id" in plan, plan
    assert "SCAN postings" not in plan, plan
    assert "SEARCH application_destinations USING INTEGER PRIMARY KEY" in plan, plan
    assert "SCAN application_destinations" not in plan, plan


def test_requirement_view_is_the_audits_own_requirement_type() -> None:
    """Locked in the plan as `RequirementView`; reusing `AuditRequirement` is what keeps the
    span slicing in one place instead of copying half of it."""
    assert RequirementView is AuditRequirement


def test_the_module_contains_no_write() -> None:
    """Read-only is a property of the SOURCE, not of the tests that happen to be written.

    A `select`-only module cannot be proven read-only by exercising it: the write would be on
    a path no test took. So the source is parsed and the three mutating constructors are
    forbidden outright, by import and by call.
    """
    source = Path(delivery_queries.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"insert", "update", "delete", "text", "exec_driver_sql"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            offenders = {alias.name for alias in node.names} & forbidden
            assert not offenders, f"delivery_queries imports {sorted(offenders)}"
        if isinstance(node, ast.Call):
            name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            assert name not in forbidden, f"delivery_queries calls {name}()"


def test_every_drain_has_a_recorded_answer_on_whether_it_holds_a_slot() -> None:
    """`DRAIN_DIRS` is one catalog with TWO ladders over it, and they drift silently.

    `queue._wanted_location` ranks all six drains into folders. `standing_slate_keys` decides, for
    the same six, whether a lead in that state may still hold a slate slot. Nothing couples them:
    a seventh drain added to the queue would be filed correctly and be invisible to the seed, so a
    lead in it would hold a slot with **no release condition at all** — permanently suppressing a
    distinct posting. That is the exact shape of the bug D-439 fixed, arriving from a new drain
    instead of from the run boundary.

    Coupling the ranking query to the queue module to fix this would put `closed_job_ids` and
    `ineligible_job_ids` on a perf-tested path for a check that never varies, so the correspondence
    is pinned here instead: every member of the catalog must appear below with a decision, and the
    decision must be the one `standing_slate_keys`' docstring argues for. Adding a drain fails this
    test until someone answers the question for it.
    """
    holds_a_slot = {
        # The owner acted, so a second copy of the same JD is now useful to them.
        "_applied": False,
        "_skipped": False,
        # A report means the eligibility decision is under investigation; neither release
        # condition (apply / skip) can ever fire, so it must not hold a slot.
        "_reported": False,
        # A closed requisition cannot be applied to. Excluded via `postings.status`, not a job set.
        "_closed": False,
        # KEPT: the twin shares the JD byte for byte, so it carries the same verdict and capping it
        # loses nothing — and `reconcile` returns the folder the moment the verdict clears.
        "_ineligible": True,
        # KEPT: a lead awaiting the owner's look is, definitionally, in front of the owner.
        "_review": True,
        # KEPT: the apply-by-hand list is in front of the owner, and apply or skip still releases it.
        "_manual": True,
        # Pending owner intent retains the existing holder until the owner resolves the lead.
        "_held": True,
        # EXCLUDED, and for the opposite reason to `_ineligible`. The lead is NOT in front of the
        # owner; its employer-board twin is, and that twin is itself a delivered lead holding the
        # slot. Letting both hold would give one job two slots and suppress a second, distinct
        # posting for as long as the pair stood.
        "_lane_copy": False,
    }
    assert set(holds_a_slot) == set(DRAIN_DIRS), (
        "a drain was added or renamed without deciding whether a lead in it may still hold a "
        "slate slot; answer it here and in standing_slate_keys' docstring"
    )
    # The table above is only as good as its agreement with the function it describes, and the
    # function's reasoning lives in its docstring. `is KEPT` is the phrase that carries the
    # decision there, so a drain flipped in one place and not the other fails here.
    doc = standing_slate_keys.__doc__ or ""
    for drain, kept in holds_a_slot.items():
        state = drain.lstrip("_")
        assert f"`{state}`" in doc, (
            f"standing_slate_keys' docstring never mentions the `{state}` drain"
        )
        assert (f"`{state}` is KEPT" in doc) == kept, (
            f"this test and standing_slate_keys' docstring disagree about `{state}`"
        )


# ------------------------------------------------- the zero-row lane gate, through the store (A3)

#: A body the bundled catalog has NOTHING to say about, so a real evaluation of it produces zero
#: requirement rows. Verified against `evaluate` in the test below rather than asserted here, so
#: the fixture cannot drift into saying something the catalog does recognise and pass vacuously.
SILENT_JD = "Join our team. We build delightful things and we value curiosity."

#: A body with exactly ONE requirement the catalog reads, from a family the default policy does not
#: treat as a blocker — so the evaluation is `eligible` with a row, which is the control the store
#: can actually produce. Under the bundled policy only the hard and experience families block, and
#: each of those sets one of the two OLDER flags, so `uncertain` with rows and no flag is not
#: reachable from the default catalog and cannot be the control here.
DEGREE_JD = "Bachelor's degree in Computer Science required."


def test_a_lead_whose_JD_yields_no_requirement_row_is_flagged_and_routed_to_review(
    engine: Engine,
) -> None:
    """A3, end to end through the read the delivery lane actually uses.

    `test_review_gate.py` passes the three booleans in literally, so it pins what the router does
    with a flag and nothing about whether the flag is ever computed or ever reaches a call site. A
    read still filtered to unconfirmed rows, or a `lane(...)` call at one of the six sites that
    forgot the new argument, leaves every one of those tests green and this one red.

    The control is a lead whose JD DOES carry a requirement row: it keeps `no_requirement_rows`
    False and stays in the apply lane, so the routing above is attributable to the predicate and
    not to the read returning True for everything.
    """
    catalog = load_rules(load_settings().config_dir)
    silent = evaluate(SILENT_JD, Facts(), Policy(), catalog)
    stated = evaluate(DEGREE_JD, Facts(), Policy(), catalog)
    # The fixtures' own premise, asserted rather than assumed: one body yields no row at all and
    # the other yields at least one. A catalog edit that makes SILENT_JD detectable fails HERE.
    assert len(silent.requirements) == 0
    assert len(stated.requirements) >= 1

    with engine.begin() as conn:
        _save_profile(conn)
        for key, body in (("silent", SILENT_JD), ("stated", DEGREE_JD)):
            posting_id, _ = _deliver(conn, key, posting_body=body, version_body=body)
            version_id = int(
                conn.execute(
                    posting_versions.select().where(posting_versions.c.posting_id == posting_id)
                ).one().id
            )
            _write_evaluation(conn, posting_id, version_id, body)

    with engine.connect() as conn:
        # Keyed by which body was seeded: `_deliver` names the artifact path after its key.
        seeded = {
            ("silent" if "/silent/" in row.tex_uri else "stated"): row
            for row in delivered_unapplied(conn, skipped=set())
        }
        held = review_job_ids(conn)
    assert set(seeded) == {"silent", "stated"}
    assert seeded["silent"].requirement_flags.no_requirement_rows is True
    assert seeded["stated"].requirement_flags.no_requirement_rows is False
    # `review_job_ids` is derived from the same `delivered_unapplied` + `lane` pair the `_review`
    # folder is, so this is the drain's own answer and not a second opinion (D-332).
    assert seeded["silent"].job_id in held
    assert seeded["stated"].job_id not in held


def test_the_seniority_hold_is_off_by_default_and_the_column_stays_inert() -> None:
    """The arming flag, and the two halves of its claim.

    **Default off.** Acting on the judge's `seniority_fit` trades apply-lane VOLUME for precision:
    validated against the audit's two strong judges on the same items, haiku caught the senior
    bodies they found AND called ~18% of entry-level bodies senior. That trade is the operator's,
    so the repo ships it disarmed.

    **Inert means `"unclear"`, never absent.** Every consumer reads
    `row.judge_seniority_fit == "no"`, so the disarmed column has to carry a value that answers
    that question `False` — a `None` would raise or, worse, compare unequal and read as a hold.
    """
    from boardwatch.core.settings import GateTier  # noqa: PLC0415
    from boardwatch.store.delivery_queries import QueueRow  # noqa: PLC0415

    assert GateTier().seniority_hold is False
    assert QueueRow.__dataclass_fields__["judge_seniority_fit"].default == "unclear"


def test_a_disarmed_hold_never_reads_the_seniority_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disarmed, the query is not merely ignored — it is not RUN.

    The flag gates one place per side on purpose (`delivered_unapplied` here, `_lead_lanes` in the
    runner) so no call site can drift from another. Asserting the reader is never called is what
    pins the gate to that one place: a second check added downstream would leave this one running
    the query and the two could then disagree about which lead is held.
    """
    import boardwatch.store.delivery_queries as dq  # noqa: PLC0415

    called = False

    def _spy(*args: object, **kwargs: object) -> dict[int, str]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(dq, "current_level_readings", _spy)
    engine = get_engine(Path(tempfile.mkdtemp()) / "data")
    ensure_schema(engine)
    with engine.connect() as conn:
        dq.delivered_unapplied(conn, skipped=set())
    assert called is False


# ------------------------------------------------------- T119: revised after the build decision


#: An ad that shares no word with `JD`, so the revision hold cannot pass over it as a small change.
REVISED = "Seeking another kind of worker for unrelated duties elsewhere."


def _built(conn: Connection, job_id: int, *, decided_at: datetime) -> None:
    """One live, permanent `built` decision for a job, written through the ledger's own writer.

    `record_disposition` rather than a hand-inserted row: the table carries three CHECK
    constraints and the permanence rule lives in `core.ledger`, so a literal row here could be
    well-formed for this test and impossible in production.
    """
    record_disposition(
        conn,
        job_id,
        disposition="built",
        reason="lead_built",
        policy_version="pv-1",
        now=decided_at,
    )


def _revised_since_build(engine: Engine) -> set[int]:
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
        return revised_since_build_ids(
            conn,
            {row.posting_id: row.job_id for row in rows},
            judge={},
            now=NOW + timedelta(days=30),
        )


def test_a_built_lead_revised_after_its_build_decision_is_reported(engine: Engine) -> None:
    """The lever (T119, the owner's ruling of 2026-09-20), end to end through the standing read.

    A `built` disposition governs its job permanently and `run_policy_version` hashes the five
    run-manifest components and NOT posting content, so a body change moves no stamp and
    `ledger reopen --stale` never fires for it. Measured live 2026-09-20: 34 of 887
    built-but-unapplied jobs (3.8%) are in exactly this state.

    The lane assertion is the wiring: the field reaches `classify` through `lane_decision`, and
    the reason it publishes is the new member rather than `unevaluated`, which is the reason this
    fixture's lead would otherwise carry. That is also the ordering claim at this level — the
    revision hold is read ABOVE the `eligible` short-circuit and therefore above `unevaluated`.
    """
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "moved")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    assert _revised_since_build(engine) == {posting_id}
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
        assert row.revised_since_build
        assert delivery_queries.lane_decision(row) == LaneDecision(
            REVIEW_DIR, "revised_since_build"
        )


def test_a_built_lead_with_no_later_version_is_not_reported(engine: Engine) -> None:
    """The control, and it is the live majority: 853 of the 887 built-but-unapplied jobs carry no
    version captured after their build decision. Asserting the absence alone would be green for a
    query that returns nothing at all, so the reason the lead DOES carry is asserted too."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "still")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
    assert _revised_since_build(engine) == set()
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
        assert not row.revised_since_build
        assert delivery_queries.lane_decision(row).reason == "unevaluated"


def test_a_revision_BEFORE_the_build_decision_is_not_reported(engine: Engine) -> None:
    """The null control that caught the owner's own probe: inverting the date comparison returns
    every built job rather than none, so a hold written `<` instead of `>` looks like a working
    feature holding 887 leads. The revision here is real and the build is simply later — the
    résumé was built against the body that is still current."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "settled")
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=1),
            body=REVISED,
            capture_reason="revised",
        )
        _built(conn, job, decided_at=NOW + timedelta(days=2))
    assert _revised_since_build(engine) == set()


def test_an_applied_lead_revised_after_its_build_is_not_re_routed(engine: Engine) -> None:
    """An applied lead is DONE. Asserted against the query directly, because `delivered_unapplied`
    excludes applied jobs and so cannot observe the filter at all — a hold that re-routed finished
    work would be invisible there and visible on every other caller.

    The control is the same fixture before the application: the query reports the lead, and
    reports nothing once it is applied."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "sent")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    job_of = {posting_id: job}
    with engine.connect() as conn:
        assert revised_since_build_ids(
            conn, job_of, judge={}, now=NOW + timedelta(days=30)
        ) == {
            posting_id
        }
    with engine.begin() as conn:
        create_application(conn, job_id=job, status="applied", source="test")
    with engine.connect() as conn:
        assert revised_since_build_ids(
            conn, job_of, judge={}, now=NOW + timedelta(days=30)
        ) == set()


def test_a_job_that_was_never_built_is_not_reported(engine: Engine) -> None:
    """The hold is about the evidence a BUILD was decided on, so a revised posting whose job holds
    no disposition at all has nothing to re-enter review from."""
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "unbuilt")
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    assert _revised_since_build(engine) == set()


def test_a_reopened_build_decision_no_longer_holds(engine: Engine) -> None:
    """Liveness is `core.ledger.is_live`'s call and never a predicate written in SQL here. A
    drained (reopened) row does not govern, so the lead is already back in front of the owner by
    the ordinary path and must not ALSO be held under this reason."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "drained")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    assert _revised_since_build(engine) == {posting_id}
    with engine.begin() as conn:
        reopen_jobs(conn, [job], now=NOW + timedelta(days=3))
    assert _revised_since_build(engine) == set()


@pytest.mark.parametrize(
    "capture_reason", ["new", "backfill_original", "backfill_from_revised_event"]
)
def test_only_a_revised_capture_fires_the_hold(engine: Engine, capture_reason: str) -> None:
    """The catalog is read positively (`== "revised"`), never as `!= "new"`.

    `new` is written only where `scan/apply.py` INSERTS a posting, so on a delivered posting it
    is the first capture and not a change to one; a post-build `new` row belongs to a SIBLING
    posting, which `_supersedes` already answers. The two `backfill_*` reasons reconstruct history
    rather than observe a change. None of the three is evidence that a body moved, and a filter
    written as "not new" would fire on two of them.
    """
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, f"cap-{capture_reason}")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason=capture_reason,
        )
    assert _revised_since_build(engine) == set()


def test_the_closure_drain_still_outranks_a_revision(engine: Engine) -> None:
    """The strongest gate above the new one, asserted through the real read rather than only in
    the classifier's own suite: a dead requisition cannot be applied to however recently its body
    moved, and filing it under `_review` would put a gone posting in the folder of live work."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "gone", status="closed")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
        assert row.revised_since_build
        assert delivery_queries.lane_decision(row) == LaneDecision(CLOSED_DIR, None)


def test_a_revision_beyond_the_first_chunk_still_holds_its_lead(engine: Engine) -> None:
    """`latest_revision_at` splits its id list into 500-id statements and merges the pieces, and
    a merge that keeps only one chunk raises nothing — it silently drops the hold. The built and
    revised lead is seeded FIRST, so it sorts last and lands in the final chunk; a row-count
    assertion alone would pass against a dropped chunk, so the assertion is that specific lead."""
    with engine.begin() as conn:
        moved, job = _deliver(conn, "moved")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=moved,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
        for index in range(ID_CHUNK_SIZE + 50):
            _deliver(conn, f"bulk-{index}")
    with engine.connect() as conn:
        rows = delivered_unapplied(conn, skipped=set())
    assert len(rows) == ID_CHUNK_SIZE + 51
    assert rows[-1].posting_id == moved
    assert rows[-1].revised_since_build
    assert not any(row.revised_since_build for row in rows[:-1])


def test_the_detail_pane_reports_the_revision_hold_the_list_reports(engine: Engine) -> None:
    """The pane builds its OWN `QueueRow`, and this file records three separate leads whose hold
    the pane could not see because one fact was read for the list and not for it — the surface
    where the reader decides whether to apply reported no hold at all. Asserted as agreement
    between the two reads rather than as a literal, so it cannot pass by both being wrong."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "moved")
        _built(conn, job, decided_at=NOW + timedelta(days=1))
        _version(
            conn,
            posting_id=posting_id,
            captured_at=NOW + timedelta(days=2),
            body=REVISED,
            capture_reason="revised",
        )
    with engine.connect() as conn:
        (listed,) = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.row.revised_since_build == listed.revised_since_build is True
    assert delivery_queries.lane_decision(detail.row) == LaneDecision(
        REVIEW_DIR, "revised_since_build"
    )


# -------------------------------------------- how far a revision has to move before it holds

#: 200 distinct words, so replacing `n` of them changes exactly `n / 200` of the text.
_BUILT_TEXT = " ".join(f"word{index}" for index in range(200))


def _changed(count: int) -> str:
    return " ".join([f"new{index}" for index in range(count)] + _BUILT_TEXT.split()[count:])


def _revision(
    conn: Connection, *, new: str, old: str = _BUILT_TEXT, key: str = "moved"
) -> tuple[int, int, int]:
    """A lead built on `old` and revised to `new`: (posting_id, job_id, new version id)."""
    _save_profile(conn)
    posting_id, job = _deliver(conn, key, version_body=old)
    _built(conn, job, decided_at=NOW + timedelta(days=1))
    version_id = _version(
        conn,
        posting_id=posting_id,
        body=new,
        captured_at=NOW + timedelta(days=2),
        capture_reason="revised",
    )
    return posting_id, job, version_id


def _listed_as_revised(engine: Engine) -> bool:
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
    return row.revised_since_build


@pytest.mark.parametrize(
    ("new", "judged", "held"),
    [
        pytest.param(_BUILT_TEXT.replace(" ", "\n\n  "), None, False, id="only-whitespace"),
        pytest.param(" ".join(reversed(_BUILT_TEXT.split())), None, False, id="reordered"),
        pytest.param(_changed(1), None, False, id="one-word-in-200"),
        pytest.param(_changed(2), None, False, id="exactly-1-percent"),
        pytest.param(_changed(3), None, True, id="above-1-percent"),
        pytest.param(_changed(10), "eligible", False, id="5-percent-cleared"),
        pytest.param(_changed(10), None, True, id="5-percent-unread"),
        pytest.param(_changed(10), "uncertain", True, id="5-percent-uncertain"),
        pytest.param(_changed(10), "ineligible", True, id="5-percent-rejected"),
        pytest.param(_changed(100), "eligible", False, id="exactly-50-percent-cleared"),
        pytest.param(_changed(101), "eligible", True, id="above-50-percent-cleared"),
        pytest.param(_changed(120), "eligible", True, id="60-percent-cleared"),
        pytest.param("  \n ", "eligible", True, id="new-text-empty"),
    ],
)
def test_a_revision_holds_by_how_much_changed_and_what_the_judge_reads(
    engine: Engine, new: str, judged: str | None, held: bool
) -> None:
    with engine.begin() as conn:
        posting_id, _, version_id = _revision(conn, new=new)
        if judged is not None:
            _write_gate_verdict(conn, posting_id, version_id, decision=judged)
    assert _listed_as_revised(engine) is held


def test_a_judge_that_cleared_only_the_old_text_does_not_release(engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _, _ = _revision(conn, new=_changed(10))
        (old_version,) = conn.execute(
            select(artifacts.c.posting_version_id)
        ).scalars()
        _write_gate_verdict(conn, posting_id, old_version, decision="eligible")
    assert _listed_as_revised(engine)


def test_an_empty_old_text_stays_held(engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _, version_id = _revision(conn, old="", new=_changed(1))
        _write_gate_verdict(conn, posting_id, version_id, decision="eligible")
    assert _listed_as_revised(engine)


def test_a_lead_with_no_resume_version_stays_held(engine: Engine) -> None:
    """The list cannot show such a lead, so the read is asked directly. The control is the same
    posting with its résumé: the same judge releases it."""
    with engine.begin() as conn:
        posting_id, job, _ = _revision(conn, new=_changed(10))

    def held() -> set[int]:
        with engine.connect() as conn:
            return revised_since_build_ids(
                conn, {posting_id: job}, judge={posting_id: "eligible"},
                now=NOW + timedelta(days=30),
            )

    assert held() == set()
    with engine.begin() as conn:
        conn.execute(artifacts.update().values(posting_version_id=None))
    assert held() == {posting_id}


def test_the_text_of_the_newest_resume_is_the_one_compared(engine: Engine) -> None:
    """A résumé built again on the new text is not stale, whatever the first one was built on."""
    with engine.begin() as conn:
        _, _, version_id = _revision(conn, new=_changed(120))
        _artifact(conn, version_id=version_id, created_at=NOW + timedelta(days=3))
    assert not _listed_as_revised(engine)


def test_a_stub_without_a_resume_is_not_a_build(engine: Engine) -> None:
    """A review-lane stub written on the new text would otherwise release a lead whose résumé
    was built on another ad."""
    with engine.begin() as conn:
        posting_id, _, version_id = _revision(conn, new=_changed(120))
        _write_gate_verdict(conn, posting_id, version_id, decision="eligible")
        _artifact(
            conn, version_id=version_id, created_at=NOW + timedelta(days=3),
            meta={"pdf_uri": None, "pending_tailor": True},
        )
    assert _listed_as_revised(engine)


def test_a_lead_with_only_a_stub_is_not_held(engine: Engine) -> None:
    """There was no build, so there is no résumé the ad could have moved away from."""
    with engine.begin() as conn:
        _revision(conn, new=_changed(120))
        conn.execute(artifacts.update().values(meta_json={"pdf_uri": None, "pending_tailor": True}))
    assert not _listed_as_revised(engine)


_CLEARED_BY_THE_RULES = "Bachelor's degree preferred."


@pytest.mark.parametrize(("judged", "held"), [("eligible", False), ("uncertain", True)])
def test_the_list_the_pane_and_the_run_give_one_answer(
    engine: Engine, judged: str, held: bool
) -> None:
    """At 5% changed only the judge's reading decides, so a caller that did not pass it, or
    passed another, would answer differently from the other two."""
    with engine.begin() as conn:
        posting_id, _, version_id = _revision(conn, new=_changed(10))
        # Cleared by the rules on the new text, so nothing but this hold can send it to review.
        assert _write_evaluation(conn, posting_id, version_id, _CLEARED_BY_THE_RULES) == "eligible"
        _write_gate_verdict(conn, posting_id, version_id, decision=judged)
    with engine.connect() as conn:
        (listed,) = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    # `_lead_lanes` reads two fields of a ranked lead, and publishes its lane, not its reason.
    lead = SimpleNamespace(posting_id=posting_id, title="Software Engineer")
    lanes, _, _ = runner._lead_lanes(engine, load_settings(), [lead])  # type: ignore[list-item]
    assert listed.revised_since_build is held
    assert detail.row.revised_since_build is held
    assert (lanes[posting_id][0] == REVIEW_DIR) is held


def test_the_detail_pane_reports_the_no_requirements_hold_the_list_reports(
    engine: Engine,
) -> None:
    """T127. The pane built its `QueueRow` with no requirement summary, so `lane_decision` saw
    `NO_REQUIREMENT_FLAGS` and served `apply` for a lead the LIST held as `no_requirements_found`
    -- 12 of 833 standing leads on 2026-09-22. Asserted as agreement between the two reads, and
    the lane is named as well, so it cannot pass by both reads losing the flag together."""
    catalog = load_rules(load_settings().config_dir)
    assert len(evaluate(SILENT_JD, Facts(), Policy(), catalog).requirements) == 0
    with engine.begin() as conn:
        _save_profile(conn)
        posting_id, _ = _deliver(conn, "silent", posting_body=SILENT_JD, version_body=SILENT_JD)
        version_id = int(
            conn.execute(
                posting_versions.select().where(posting_versions.c.posting_id == posting_id)
            ).one().id
        )
        _write_evaluation(conn, posting_id, version_id, SILENT_JD)
    with engine.connect() as conn:
        (listed,) = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, posting_id)
    assert detail is not None
    assert detail.row.requirement_flags == listed.requirement_flags
    assert listed.requirement_flags.no_requirement_rows is True
    assert delivery_queries.lane_decision(detail.row) == delivery_queries.lane_decision(
        listed
    ) == LaneDecision(REVIEW_DIR, "no_requirements_found")


# --- T92: normalising the provider's `employmentType` -------------------------------------------


def test_the_provider_employment_type_normaliser_folds_every_non_hold_to_none() -> None:
    """`None` has to mean all three non-holds, because `review_gate` only checks `is not None`.

    `json_extract` yields NULL both when the key is absent and when the provider stored an
    explicit null, and a full-time value is a stated non-hold — a reader cannot act on any of the
    three, so collapsing them here is what keeps provider vocabulary out of the classifier.
    """
    from boardwatch.store.delivery_queries import _provider_employment_type

    assert _provider_employment_type(None) is None
    assert _provider_employment_type("FullTime") is None
    assert _provider_employment_type("") is None
    assert _provider_employment_type("   ") is None


def test_the_provider_employment_type_normaliser_passes_a_hold_through_verbatim() -> None:
    """VERBATIM, because the chip quotes it: the reader acts on the provider's own word.

    The four values are the ones the live fleet actually carries (measured 2026-09-22: Contract
    808, Intern 216, PartTime 38, Temporary 28 open postings), not a hand-picked sample.
    """
    from boardwatch.store.delivery_queries import _provider_employment_type

    for value in ("Contract", "Intern", "PartTime", "Temporary"):
        assert _provider_employment_type(value) == value
    # surrounding whitespace is not a different engagement
    assert _provider_employment_type("  Contract  ") == "Contract"


def test_the_full_time_sentinel_is_the_value_the_live_fleet_writes() -> None:
    """Pins the sentinel against the provider's spelling rather than a paraphrase of it.

    22,540 of the 23,630 open postings carrying the field state exactly this, so a typo here
    would turn the whole full-time corpus into a review hold.
    """
    from boardwatch.store.delivery_queries import _FULL_TIME_EMPLOYMENT_TYPE

    assert _FULL_TIME_EMPLOYMENT_TYPE == "FullTime"


def test_verified_destination_is_shared_by_queue_detail_and_applied(engine: Engine) -> None:
    from boardwatch.store.application_destinations import record_application_destination
    source = "https://www.linkedin.com/jobs/view/123"
    target = "https://jobs.ashbyhq.com/acme/123"
    with engine.begin() as conn:
        pid, job = _deliver(conn, "resolved", url=source)
        control, _ = _deliver(conn, "control")
        record_application_destination(conn, posting_id=pid, url=target, source_url=source,
                                       evidence_ref="ledger.json#123", verified_at=NOW)
    with engine.connect() as conn:
        rows = {r.posting_id: r for r in delivered_unapplied(conn, skipped=set())}
        assert rows[pid].apply_url == target
        assert rows[control].apply_url == "https://boards.test/apply"
        detail = queue_detail(conn, pid)
        assert detail is not None and detail.row.apply_url == target
    with engine.begin() as conn:
        create_application(conn, job_id=job, status="applied", source="test")
    with engine.connect() as conn:
        assert delivery_queries.applied_rows(conn)[0].apply_url == target


def test_the_queue_lists_last_host_leads_after_the_rest(engine: Engine, tmp_path: Path) -> None:
    """D-716. Delivered most recently, the Indeed lead would be listed first with no score to
    rank by; `last_hosts` puts it after the older lead, in the apply lane and on the page."""
    from boardwatch.delivery.api import ApiContext, queue_payload

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    routes = 'auto_hosts = ["ashbyhq.com"]\nunresolved_hosts = ["indeed.com"]\n'
    ctx = ApiContext(settings=load_settings(), out_root=tmp_path, queue_root=tmp_path,
                     owner_name="Example", platform="darwin")
    with engine.begin() as conn:
        older, _ = _deliver(conn, "older", url="https://boards.test/apply",
                            delivered_at=NOW - timedelta(days=2))
        indeed, _ = _deliver(conn, "indeed", url="https://www.indeed.com/viewjob?jk=1",
                             delivered_at=NOW)

    def order() -> list[int]:
        with engine.connect() as conn:
            payload = queue_payload(conn, ctx)
        listed = [r["posting_id"] for r in payload["rows"] + payload["review"]]
        return [pid for pid in listed if pid in (older, indeed)]

    (config / "apply-routes.toml").write_text(routes)
    assert order() == [indeed, older]  # the precondition: without the list, Indeed is first
    (config / "apply-routes.toml").write_text(routes + 'last_hosts = ["indeed.com"]\n')
    assert order() == [older, indeed]


def test_destination_drives_web_route_without_mutating_source(engine: Engine, tmp_path: Path) -> None:
    from boardwatch.delivery.api import ApiContext, queue_payload
    from boardwatch.store.application_destinations import record_application_destination

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "apply-routes.toml").write_text(
        'auto_hosts = ["ashbyhq.com"]\nunresolved_hosts = ["linkedin.com"]\n'
    )
    source = "https://www.linkedin.com/jobs/view/123"
    target = "https://jobs.ashbyhq.com/acme/123"
    with engine.begin() as conn:
        pid, _ = _deliver(conn, "one", url=source)
        record_application_destination(conn, posting_id=pid, url=target, source_url=source,
                                       evidence_ref="ledger.json#123", verified_at=NOW)
    ctx = ApiContext(settings=load_settings(), out_root=tmp_path, queue_root=tmp_path,
                     owner_name="Example", platform="darwin")
    with engine.connect() as conn:
        payload = queue_payload(conn, ctx)
        rows = payload["rows"] + payload["review"]
        row = next(r for r in rows if r["posting_id"] == pid)
        assert row["apply_url"] == target
        assert row["apply_route"] == "auto"
        assert conn.execute(text("SELECT url FROM postings WHERE id=:pid"), {"pid": pid}).scalar_one() == source


# --- D-800: one strike renders closed, and which leads are in view ------------------------------


def _strike(engine: Engine, posting_id: int, strikes: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE postings SET death_strikes = :n WHERE id = :i"),
            {"n": strikes, "i": posting_id},
        )


@pytest.mark.parametrize(("watched", "before"), [(True, "open"), (False, "unverifiable")])
def test_a_struck_lead_renders_closed_until_the_counter_returns_to_zero(
    engine: Engine, watched: bool, before: str
) -> None:
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "struck", watched=watched)

    _strike(engine, posting_id, 1)
    with engine.connect() as conn:
        [row] = delivered_unapplied(conn, skipped=set())
        assert (row.status, row.closed) == ("closed", True)
        assert closed_job_ids(conn) == {job}

    _strike(engine, posting_id, 0)
    with engine.connect() as conn:
        [row] = delivered_unapplied(conn, skipped=set())
        assert (row.status, row.closed) == (before, False)
        assert closed_job_ids(conn) == set()


def test_a_strike_does_not_change_the_applied_pages_posting_status(engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "applied")
        create_application(conn, job_id=job, status="applied", source="test")
    _strike(engine, posting_id, 1)

    with engine.connect() as conn:
        [row] = applied_rows(conn)

    assert row.posting_status == "open"


def test_the_applied_page_reads_a_job_that_holds_two_postings(engine: Engine) -> None:
    """One job, two postings, one application: the winner is chosen between them."""
    with engine.begin() as conn:
        first, job = _deliver(conn, "first")
        _deliver(conn, "second", job_id=job)
        create_application(conn, job_id=job, status="applied", source="test")

    with engine.connect() as conn:
        rows = applied_rows(conn)

    assert [r.job_id for r in rows] == [job]


def test_leads_in_view_splits_the_apply_list_from_the_leads_set_aside(engine: Engine) -> None:
    facts = Facts(work_authorization=WorkAuthFact(status="needs_sponsorship", jurisdiction="us"))
    policy = Policy(families={"work_auth": "blocker"})
    config_dir = load_settings().config_dir
    catalog = load_rules(config_dir)
    jobs_by_key: dict[str, int] = {}
    posting_by_key: dict[str, int] = {}
    with engine.begin() as conn:
        _save_profile(conn)
        save_eligibility(
            conn, facts_json=facts_payload(facts), policy_json=policy.model_dump(mode="json")
        )
        read = as_engine_reads(facts, config_dir)
        for key, body in (
            ("listed", DEGREE_JD),
            ("struck", DEGREE_JD),
            ("skipped", DEGREE_JD),
            ("aside", SILENT_JD),
            ("ineligible", "Applicants must be authorized to work in the United States."),
        ):
            posting_id, job = _deliver(conn, key, posting_body=body, version_body=body)
            version_id = int(
                conn.execute(
                    posting_versions.select().where(posting_versions.c.posting_id == posting_id)
                ).one().id
            )
            write_evaluation(
                conn,
                posting_version_id=version_id,
                identity=build_identity(
                    posting_version_id=version_id, facts=read, policy=policy, catalog=catalog,
                    declared_fields=declared_fields(),
                ),
                result=evaluate(body, read, policy, catalog),
            )
            jobs_by_key[key], posting_by_key[key] = job, posting_id
        mark_job_skipped(conn, job_id=jobs_by_key["skipped"], at=NOW)
    _strike(engine, posting_by_key["struck"], 1)

    with engine.connect() as conn:
        on_the_list, set_aside = leads_in_view(conn)
        verdicts = {r.job_id: r.verdict for r in delivered_unapplied(conn, skipped=set())}

    # The fixture's premise: the ineligible lead really reads ineligible.
    assert verdicts[jobs_by_key["ineligible"]] == "ineligible"
    assert on_the_list == {jobs_by_key["listed"], jobs_by_key["struck"]}
    assert set_aside == {jobs_by_key["aside"]}
