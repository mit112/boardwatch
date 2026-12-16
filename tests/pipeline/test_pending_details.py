"""T354: a failed Workday detail is kept as a pending-detail record and retried from the
stored listing row, never by rediscovering it in the listing.

Each test is one or more nights against a fake Workday host whose detail answer for a row
is scripted per night, with the clock pinned per night so cooldown and age bounds are
measured in days, not sleeps. The pending record itself is read and seeded with raw SQL:
the table is the deliverable under test, and these tests must fail on the code that has
no such table at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, insert, select, text

from boardwatch.core.models import BoardSnapshot
from boardwatch.core.settings import Settings
from boardwatch.rank.listing_gate import LISTING_GATE_OFF_KEY
from boardwatch.reports.run_funnel import ScanContext, funnel_to_dict, funnel_to_markdown
from boardwatch.scan.coordinator import ScanSummary, run_scan
from boardwatch.scan.sweep import sweep_slots
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting

pytestmark = pytest.mark.usefixtures("no_real_sleep")

HOST = "acme.wd5.myworkdayjobs.com"
SLUG = f"{HOST}/acme/AcmeCareers"
LIST_URL = f"https://{HOST}/wday/cxs/acme/AcmeCareers/jobs"
TODAY, OLD = "Posted Today", "Posted 30+ Days Ago"


def _row(pid: str, *, title: str = "Engineer", posted: str = TODAY) -> dict[str, Any]:
    return {
        "title": title,
        "externalPath": f"/job/Austin/Role_{pid}",
        "locationsText": "Austin, TX",
        "postedOn": posted,
    }


def _detail(pid: str, *, title: str = "") -> dict[str, Any]:
    return {
        "jobPostingInfo": {
            "title": title or f"Engineer {pid}",
            "jobDescription": f"<p>Body for {pid}.</p>",
            "location": "Austin, TX",
            "startDate": "2026-12-01",
            "externalUrl": f"https://{HOST}/en-US/AcmeCareers/job/Austin/Role_{pid}",
            "remoteType": "On-site",
        }
    }


class _Host:
    """One fake Workday tenant. `requests` logs (method, url) in send order."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.detail_status: dict[str, int] = {}
        self.detail_payloads: dict[str, dict[str, Any]] = {}
        self.fail_offsets: set[int] = set()
        self.requests: list[tuple[str, str]] = []
        # Offsets of the listing POSTs, in send order (the request log keeps only URLs).
        self.offsets: list[int] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url)))
        if request.method == "GET":
            pid = str(request.url).rsplit("_", 1)[-1]
            status = self.detail_status.get(pid, 200)
            if status != 200:
                return httpx.Response(status)
            return httpx.Response(200, json=self.detail_payloads.get(pid, _detail(pid)))
        offset = int(__import__("json").loads(request.content)["offset"])
        self.offsets.append(offset)
        if offset in self.fail_offsets:
            return httpx.Response(500)
        page = self.rows[offset : offset + 20]
        return httpx.Response(
            200,
            json={
                "jobPostings": page,
                "facets": [],
                "total": len(self.rows) if offset == 0 else 0,
            },
        )

    def detail_gets(self, pid: str | None = None) -> list[str]:
        return [
            url
            for method, url in self.requests
            if method == "GET" and (pid is None or url.endswith(f"Role_{pid}"))
        ]

    def listing_offsets(self) -> list[int]:
        return list(self.offsets)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _pin_clock(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    from boardwatch.providers import base as provider_base
    from boardwatch.providers import workday as workday_module
    from boardwatch.scan import apply as apply_module
    from boardwatch.scan import coordinator as coordinator_module
    from boardwatch.store import queries as queries_module

    for module in (workday_module, apply_module, coordinator_module, queries_module, provider_base):
        monkeypatch.setattr(module, "utcnow", clock)


def _settings(
    tmp_path: Path, *, budget: int = 500, armed: tuple[str, ...] = (), retries: int = 1
) -> Settings:
    return Settings(
        data_dir=tmp_path,
        config_dir=tmp_path,
        retry_attempts=retries,
        scan_workers=1,
        detail_fetch_budget=budget,
        head_scan_providers=armed,
    )


def _company(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(
            conn.execute(
                insert(tables.companies).values(
                    name="Acme", provider="workday", slug=SLUG, source="user", watched=True
                )
            ).inserted_primary_key[0]  # type: ignore[index]
        )


def _seed_open(engine: Engine, company_id: int, pid: str, now: datetime) -> None:
    with engine.begin() as conn:
        job_id = int(
            conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]  # type: ignore[index]
        )
        insert_posting(
            conn,
            company_id=company_id,
            provider_posting_id=pid,
            title="Engineer",
            normalized_title="engineer",
            url=f"https://{HOST}/en-US/AcmeCareers/job/Austin/Role_{pid}",
            locations_json=["Austin, TX"],
            remote_policy="onsite",
            first_seen_at=now,
            last_seen_at=now,
            status="open",
            consecutive_missing=0,
            content_hash=f"seed-{pid}",
            body_text=f"seed body {pid}",
            job_id=job_id,
        )


def _pending(engine: Engine) -> list[Any]:
    rows: list[Any] = []
    with engine.connect() as conn:
        rows = list(
            conn.execute(
                text(
                    "SELECT provider_posting_id, kind, failed_nights, first_seen_at,"
                    " last_seen_at, last_tried_at, last_status FROM pending_details"
                    " ORDER BY provider_posting_id"
                )
            ).all()
        )
    # sqlite3 hands a DATETIME column back as its stored text on this path; compare the
    # instants, not the spellings (the ORM columns elsewhere return datetimes).
    parsed: list[Any] = []
    for row in rows:
        values = dict(row._mapping)
        for key in ("first_seen_at", "last_seen_at", "last_tried_at"):
            if isinstance(values[key], str):
                values[key] = datetime.fromisoformat(values[key])
        parsed.append(type("PendingRow", (), values)())
    return parsed


def _seed_pending(
    engine: Engine,
    company_id: int,
    pid: str,
    *,
    first_seen: datetime,
    last_seen: datetime | None = None,
    failed_nights: int = 1,
    last_tried: datetime | None = None,
    kind: str = "failed",
    listing: dict[str, Any] | None = None,
) -> None:
    import json

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO pending_details (company_id, provider_posting_id, listing_json,"
                " kind, first_seen_at, last_seen_at, failed_nights, last_tried_at, last_status)"
                " VALUES (:cid, :pid, :listing, :kind, :first, :last, :fn, :tried, :status)"
            ),
            {
                "cid": company_id,
                "pid": pid,
                "listing": json.dumps(listing if listing is not None else _row(pid)),
                "kind": kind,
                "first": first_seen,
                "last": last_seen if last_seen is not None else first_seen,
                "fn": failed_nights,
                "tried": last_tried,
                "status": 500 if last_tried is not None else None,
            },
        )


def _posting(engine: Engine, company_id: int, pid: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            select(tables.postings).where(
                tables.postings.c.company_id == company_id,
                tables.postings.c.provider_posting_id == pid,
            )
        ).first()


def _scan(engine: Engine, settings: Settings, host: _Host) -> Any:
    host.requests.clear()
    host.offsets.clear()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=host.handler)
        return run_scan(engine, settings, finish=False)


def _two_nights_ago(day: datetime) -> datetime:
    return day - timedelta(days=2)


def _body(engine: Engine, company_id: int, pid: str) -> str | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(tables.posting_blobs.c.body)
            .join(tables.postings, tables.postings.c.id == tables.posting_blobs.c.posting_id)
            .where(
                tables.postings.c.company_id == company_id,
                tables.postings.c.provider_posting_id == pid,
            )
        ).first()
    return None if row is None else str(row.body)


def test_a_failed_detail_heals_from_the_stored_listing_row_under_a_head_scan(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ticket's smallest replay: R's detail answers 500 on night 1 and 200 on night 2,
    with R past the head scan's stop point on night 2. R is stored on night 2 with one
    detail request, its first/last sighting from night 1's listing (never the detail
    read's time), after the new row V's detail, and nothing closes or reopens."""
    from datetime import date

    company_id = _company(engine)
    slot = sweep_slots([(company_id, 1)], 7)[company_id]
    day1 = date(2026, 12, 10)
    while day1.toordinal() % 7 == slot or (day1 + timedelta(days=1)).toordinal() % 7 == slot:
        day1 += timedelta(days=1)
    night1 = datetime.combine(day1, datetime.min.time()).replace(hour=10)
    clock = _Clock(night1)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    settings = _settings(tmp_path, armed=("workday",))

    known = [f"JR{n}" for n in range(1, 85)]
    host.rows = [_row(pid, posted=TODAY if i < 20 else OLD) for i, pid in enumerate(known)]
    host.rows.append(_row("JR99", posted=OLD))
    host.detail_status = {"JR99": 500}
    _scan(engine, settings, host)

    # Night 1: R is a pending record, never a posting the corpus can see.
    assert _posting(engine, company_id, "JR99") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.kind, r.failed_nights) for r in pend] == [
        ("JR99", "failed", 1)
    ]
    assert pend[0].first_seen_at == night1

    # Arm the head scan the way a drained night 1 would have (its partial verdict correctly
    # advanced no window), on a fresh engine over the same store: the restart.
    with engine.begin() as conn:
        conn.execute(
            insert(tables.board_windows).values(
                company_id=company_id,
                board_url=LIST_URL,
                gate_key=LISTING_GATE_OFF_KEY,
                released_through=night1,
                swept_through=night1,
            )
        )
    engine2 = get_engine(tmp_path)
    ensure_schema(engine2)

    clock.now = night1 + timedelta(days=1)
    host.rows = [_row("JR200", posted=TODAY)] + [
        _row(pid, posted=TODAY if i < 19 else OLD) for i, pid in enumerate(known)
    ] + [_row("JR99", posted=OLD)]
    host.detail_status = {}
    _scan(engine2, settings, host)

    healed = _posting(engine2, company_id, "JR99")
    assert healed is not None
    assert healed.first_seen_at == night1  # the listing sighting, never the detail time
    assert healed.last_seen_at == night1
    assert healed.status == "open"
    assert _pending(engine2) == []
    gets = host.detail_gets()
    assert [u.rsplit("_", 1)[-1] for u in gets] == ["JR200", "JR99"]  # new work first, one retry
    with engine2.connect() as conn:
        kinds = {
            row.kind
            for row in conn.execute(
                select(tables.posting_events.c.kind)
            ).all()
        }
    assert kinds == {"new"}  # neither night closed or reopened anything


def test_a_still_failing_row_follows_the_cooldown(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 failed nights, then one retry a week: nights 2 and 3 retry, night 4 does not,
    and the night a week after the third failure does."""
    _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    host.detail_status = {"JR99": 500}
    settings = _settings(tmp_path)

    host.rows = [_row("JR1"), _row("JR99")]
    _scan(engine, settings, host)
    assert [(r.provider_posting_id, r.failed_nights) for r in _pending(engine)] == [
        ("JR99", 1)
    ]

    # Nights 2+: a listing that fails on page 2 (partial, so no drain) and never lists R.
    host.rows = [_row("JR1")] + [_row(f"JR1{n}") for n in range(10, 29)]
    host.fail_offsets = {20}
    for night, expected_gets, expected_failed in ((2, 1, 2), (3, 1, 3), (4, 0, 3)):
        clock.now = t0 + timedelta(days=night - 1)
        _scan(engine, settings, host)
        assert len(host.detail_gets("JR99")) == expected_gets, f"night {night}"
        assert _pending(engine)[0].failed_nights == expected_failed

    clock.now = t0 + timedelta(days=2 + 7)  # a week after the third failed night
    _scan(engine, settings, host)
    assert len(host.detail_gets("JR99")) == 1
    assert _pending(engine)[0].failed_nights == 4


def test_the_age_bound_drops_the_record_without_a_fetch(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 14 days old the record is dropped and its detail is never asked for again."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0 + timedelta(days=14))
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine,
        company_id,
        "JR99",
        first_seen=t0,
        failed_nights=4,
        last_tried=t0 + timedelta(days=7),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}  # partial: the drain cannot be what drops it
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    assert _pending(engine) == []
    assert _posting(engine, company_id, "JR99") is None


@pytest.mark.parametrize("gone_status", [404, 410])
def test_a_gone_answer_drops_the_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone_status: int
) -> None:
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}
    host.detail_status = {"JR99": gone_status}
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets("JR99")) == 1
    assert _pending(engine) == []
    assert _posting(engine, company_id, "JR99") is None  # a gone answer closes nothing


def test_a_full_sweep_that_no_longer_lists_the_id_drops_the_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full sweep is the drain: a complete listing without the id drops the record
    without asking for its detail, and closes nothing."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR5", t0)
    host = _Host()
    host.rows = [_row("JR5")]  # a complete, short listing
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    assert _pending(engine) == []
    kept = _posting(engine, company_id, "JR5")
    assert kept is not None and kept.status == "open" and kept.consecutive_missing == 0


def test_retries_are_capped_per_board_and_by_the_remaining_detail_budget(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most 20 retries a board a night, and only what the detail budget has left after
    the board's own new rows: valid postings always go first."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    for n in range(100, 125):
        _seed_pending(
            engine,
            company_id,
            f"JR{n}",
            first_seen=t0 - timedelta(days=2) + timedelta(minutes=n),
            last_tried=t0 - timedelta(days=1),
        )
    for n in range(500, 520):
        _seed_open(engine, company_id, f"JR{n}", t0)
    host = _Host()
    host.rows = [_row(f"JR{n}") for n in range(500, 520)]
    host.fail_offsets = {20}  # partial, so the drain cannot drop the unretried five
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets()) == 20
    assert len(_pending(engine)) == 5
    healed = {f"JR{n}" for n in range(100, 120)}
    with engine.connect() as conn:
        stored = {
            str(r.provider_posting_id)
            for r in conn.execute(
                select(tables.postings.c.provider_posting_id).where(
                    tables.postings.c.company_id == company_id,
                    tables.postings.c.provider_posting_id.in_(sorted(healed)),
                )
            ).all()
        }
    assert stored == healed


def test_only_the_remaining_budget_retries_after_new_rows(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    for n in range(100, 110):
        _seed_pending(
            engine,
            company_id,
            f"JR{n}",
            first_seen=t0 - timedelta(days=2) + timedelta(minutes=n),
            last_tried=t0 - timedelta(days=1),
        )
    for n in range(600, 617):
        _seed_open(engine, company_id, f"JR{n}", t0)
    host = _Host()
    host.rows = [_row("JN1"), _row("JN2"), _row("JN3")] + [_row(f"JR{n}") for n in range(600, 617)]
    host.fail_offsets = {20}
    _scan(engine, _settings(tmp_path, budget=5), host)
    gets = [u.rsplit("_", 1)[-1] for u in host.detail_gets()]
    assert gets[:3] == ["JN1", "JN2", "JN3"]  # the board's own new rows first
    assert gets[3:] == ["JR100", "JR101"]  # then only what the budget has left
    assert len(_pending(engine)) == 8


def test_a_throw_on_one_retry_does_not_stop_the_sweep(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oldest record's detail parses to nothing (no title anywhere): its retry fails,
    and the next record still heals."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine,
        company_id,
        "JR301",
        first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
        listing={"title": "", "externalPath": "/job/Austin/Role_JR301",
                 "locationsText": "Austin, TX", "postedOn": TODAY},
    )
    _seed_pending(
        engine,
        company_id,
        "JR302",
        first_seen=t0 - timedelta(days=2) + timedelta(minutes=1),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR7{n}") for n in range(19)]
    host.fail_offsets = {20}
    host.detail_payloads = {"JR301": {"jobPostingInfo": {"title": ""}}}
    _scan(engine, _settings(tmp_path), host)
    assert _posting(engine, company_id, "JR302") is not None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights) for r in pend] == [("JR301", 2)]


def test_a_pending_record_is_never_a_posting(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ranking, eligibility and delivery read `postings`; a pending record lives only in
    its own table, so none of them can see it before it heals."""
    _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]
    host.detail_status = {"JR99": 500}
    _scan(engine, _settings(tmp_path), host)
    with engine.connect() as conn:
        assert conn.execute(
            select(tables.postings.c.id).where(
                tables.postings.c.provider_posting_id == "JR99"
            )
        ).first() is None
        assert conn.execute(
            select(tables.posting_versions.c.id)
        ).first() is not None  # JR1 stored; the corpus itself is alive
    assert [r.provider_posting_id for r in _pending(engine)] == ["JR99"]


# --- Review round 1 (Codex) -------------------------------------------------
#
# Each test below names the finding it defends. They were written against the
# pre-fix code and confirmed failing there before the fix landed.


def test_a_retry_answering_an_error_payload_never_heals(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 1: a 200 whose body is an error object holds no `jobPostingInfo` — it is
    a FAILED try, not a heal. The stored listing title must never manufacture a
    posting from a detail that carries no body: before the fix this stored an
    empty-body posting and deleted the record as healed."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}  # partial: the drain cannot be what drops it
    host.detail_payloads = {"JR99": {"errorCode": "maintenance"}}
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets("JR99")) == 1
    assert _posting(engine, company_id, "JR99") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR99", 2, 200)
    ]


def test_a_pending_job_with_no_title_is_dropped_and_its_board_can_close(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T436: the retry reads the body and finds no title on either side. That is the employer's
    posting, not a failed read, so the record goes, nothing is stored, and the board is complete:
    a job it no longer lists collects its miss. The stored record was Amcor's and Copart's."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    _pin_clock(monkeypatch, _Clock(t0))
    untitled = {"externalPath": "/job/_JR99", "bulletFields": ["JR99"], "postedOn": OLD}
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1), listing=untitled,
    )
    _seed_open(engine, company_id, "JR1", t0 - timedelta(days=3))
    _seed_open(engine, company_id, "JR2", t0 - timedelta(days=3))
    host = _Host()
    host.rows = [_row("JR1"), untitled]
    host.detail_payloads = {
        "JR99": {"jobPostingInfo": {"title": "", "jobDescription": "<p>Pack boxes.</p>"}}
    }
    _scan(engine, _settings(tmp_path), host)
    with engine.connect() as conn:
        assert conn.execute(select(tables.board_scans.c.status)).scalars().all() == ["complete"]
    assert _pending(engine) == []
    assert _posting(engine, company_id, "JR99") is None
    assert _posting(engine, company_id, "JR2").consecutive_missing == 1
    assert _posting(engine, company_id, "JR1").consecutive_missing == 0


@pytest.mark.parametrize(
    "detail_payload",
    [
        {"errorCode": "maintenance"},
        {"jobPostingInfo": {}},
        {"jobPostingInfo": {"title": "Engineer JR88"}},
        {"jobPostingInfo": {"jobDescription": "<p> real body </p>"}},
    ],
)
def test_a_detail_without_evidence_never_stores_an_empty_posting(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detail_payload: Any
) -> None:
    """An ordinary new row gets the same evidence bar as a retry (blocker 1's other
    half): a detail with no title of its own and no body text is a failed try, never
    a stored posting with an empty body."""
    _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    host.rows = [_row("JR88")]
    host.detail_payloads = {"JR88": detail_payload}
    _scan(engine, _settings(tmp_path), host)
    assert _posting(engine, _company_id_of(engine), "JR88") is None
    assert [(r.provider_posting_id, r.failed_nights) for r in _pending(engine)] == [
        ("JR88", 1)
    ]


def _company_id_of(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(tables.companies.c.id)).scalar_one())


def test_a_rediscovered_pending_row_is_retried_like_any_pending_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 2: a pending id the listing names again is owned by the retry sweep,
    not the ordinary detail loop — so the 20-per-night cap, cooldown, age bound and
    gone handling apply to it, and a heal deletes its record. Its first sighting
    stays the record's original; its last sighting is tonight's listing sighting
    (T354 follow-up (a)), never the retry night's clock alone."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    first_seen = t0 - timedelta(days=2)
    last_seen = first_seen + timedelta(days=1)
    for n in range(100, 121):
        _seed_pending(
            engine,
            company_id,
            f"JR{n}",
            first_seen=first_seen + timedelta(minutes=n),
            last_seen=last_seen + timedelta(minutes=n),
            last_tried=t0 - timedelta(days=1),
        )
    host = _Host()
    # One full page (20 pending rows) plus a short second page (the 21st pending
    # row and the new row): the listing is complete and clean, so only the
    # provider's own sweep flag — not the dump — can keep the 21st record.
    host.rows = [_row(f"JR{n}") for n in range(100, 121)] + [_row("JN1")]
    _scan(engine, _settings(tmp_path, budget=21), host)
    gets = [u.rsplit("_", 1)[-1] for u in host.detail_gets()]
    assert gets == ["JN1"] + [f"JR{n}" for n in range(100, 120)]
    healed = _posting(engine, company_id, "JR100")
    assert healed is not None
    assert healed.first_seen_at == first_seen + timedelta(minutes=100)
    # JR100 was LISTED tonight, so tonight's sighting is its last sighting
    # (T354 follow-up (a)/(b)); an unlisted heal keeps the record's own.
    assert healed.last_seen_at == t0
    # The 21st pending row was never asked (cap spent); its record keeps the ORIGINAL
    # sightings, refreshes only the listing row, and failed_nights does not move.
    pend = {r.provider_posting_id: r for r in _pending(engine)}
    assert set(pend) == {"JR120"}
    assert pend["JR120"].first_seen_at == first_seen + timedelta(minutes=120)
    assert pend["JR120"].last_seen_at == t0  # the listing sighting of tonight
    assert pend["JR120"].failed_nights == 1


def test_an_aged_rediscovered_pending_row_expires_without_a_fetch(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 2, age half: a listed pending row at the age bound expires like an
    unlisted one — no detail ask, record dropped."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=14),
        failed_nights=4, last_tried=t0 - timedelta(days=7),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]  # complete listing, R still listed
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    assert _pending(engine) == []
    assert _posting(engine, company_id, "JR99") is None


def test_a_cooling_down_rediscovered_pending_row_gets_no_fetch(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 2, cooldown half: a listed pending row inside its 7-day cooldown is not
    asked tonight, and its record refreshes to tonight's listing sighting."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=9),
        failed_nights=3, last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]
    host.fail_offsets = {20}  # page-2 failure: partial, so only the cooldown governs
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights) for r in pend] == [("JR99", 3)]
    assert pend[0].first_seen_at == t0 - timedelta(days=9)
    assert pend[0].last_seen_at == t0


def test_a_gone_rediscovered_pending_row_drops_its_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 2, gone half — SUPERSEDED by fix round 1 (breaker 2 B1): a listed
    pending row whose detail answers 404 is a FAILED try, never a `gone` drop
    (the board lists the id tonight). The record survives, sighted tonight,
    with the typed status kept; `gone` drops are for unlisted records only —
    see `test_a_gone_answer_drops_the_record` for that arm."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]
    host.detail_status = {"JR99": 404}
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets("JR99")) == 1
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR99", 2, 404)
    ]
    assert pend[0].last_seen_at == t0
    assert _posting(engine, company_id, "JR99") is None


def test_all_details_failed_still_records_the_pending_outcomes(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 3: a board whose every detail fails is `failed`, but the rows it opened
    are real acquisition state — the failed snapshot carries them and apply persists
    them, instead of losing the row the mechanism exists to keep."""
    _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]
    host.detail_status = {"JR1": 500, "JR99": 500}
    _scan(engine, _settings(tmp_path), host)
    assert sorted(r.provider_posting_id for r in _pending(engine)) == ["JR1", "JR99"]


def test_a_board_its_deadline_cuts_after_a_heal_keeps_the_pending_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3, defect 2: a board its deadline cuts is failed and keeps NO
    postings — so a `healed` outcome carried onto that verdict would delete the
    pending record while the healed posting is never stored, and a carried
    `dropped` would delete on a board that was not fully read. Only outcomes
    that never needed the snapshot's postings survive the cap; a `failed` one
    still reconciles."""
    from boardwatch.core.models import BoardSnapshot, PendingDetailOutcome
    from boardwatch.scan.apply import apply_board
    from boardwatch.scan.workers import board_deadline_snapshot
    from boardwatch.store.queries import insert_run

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    for pid in ("JR97", "JR98", "JR99"):
        _seed_pending(
            engine, company_id, pid, first_seen=t0 - timedelta(days=2),
            last_tried=t0 - timedelta(days=1),
        )

    def outcome(pid: str, disposition: str, status: int) -> PendingDetailOutcome:
        return PendingDetailOutcome(
            provider_posting_id=pid, listing=_row(pid), kind="failed",
            first_seen_at=t0 - timedelta(days=2), last_seen_at=t0 - timedelta(days=2),
            failed_nights=1, last_tried_at=t0, last_status=status,
            disposition=disposition,  # type: ignore[arg-type]
        )

    snapshot = BoardSnapshot(
        status="partial", postings=[], url=LIST_URL, error="late error",
        pending_outcomes=(
            outcome("JR99", "healed", 200),
            outcome("JR98", "dropped", 500),
            outcome("JR97", "failed", 500),
        ),
    )
    verdict = board_deadline_snapshot(LIST_URL, 30.0, counts_from=snapshot)
    assert verdict.status == "failed" and verdict.postings == []
    assert [o.provider_posting_id for o in verdict.pending_outcomes] == ["JR97"]
    run_id = insert_run(engine)
    apply_board(engine, verdict, company_id, run_id)
    # JR99 and JR98 ride untouched (their outcomes never reached the verdict);
    # JR97's failed try reconciled. No posting was stored for anyone.
    assert [(r.provider_posting_id, r.failed_nights) for r in _pending(engine)] == [
        ("JR97", 1), ("JR98", 1), ("JR99", 1),
    ]
    assert _posting(engine, company_id, "JR99") is None
    assert _posting(engine, company_id, "JR98") is None


def test_a_cap_failed_board_still_reconciles_its_pending_outcomes(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 3, cap half: a board the deadline cut returns `failed`, but apply still
    reconciles the pending outcomes its (carried) snapshot holds."""
    from boardwatch.core.models import BoardSnapshot, PendingDetailOutcome
    from boardwatch.scan.apply import apply_board
    from boardwatch.store.queries import insert_run

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    snapshot = BoardSnapshot(
        status="failed", postings=[], url=LIST_URL, error="board deadline 30s exceeded",
        pending_outcomes=(
            PendingDetailOutcome(
                provider_posting_id="JR99", listing=_row("JR99"), kind="failed",
                first_seen_at=t0, last_seen_at=t0, failed_nights=1,
                last_tried_at=t0, last_status=500, disposition="failed",
            ),
        ),
    )
    run_id = insert_run(engine)
    apply_board(engine, snapshot, company_id, run_id)
    assert [r.provider_posting_id for r in _pending(engine)] == ["JR99"]


def test_a_partial_board_never_drains_pending_records(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 4: a board that turned partial AFTER a clean listing (a detail error)
    must not drop records as if it had swept in full — the sweep flag is read off the
    FINAL error list, not the listing's."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    host = _Host()
    # One complete page listing R's board-mate as a NEW row whose detail fails: the
    # listing itself is clean, so before the fix `swept_in_full` was True here and
    # R's record dropped without a fetch.
    host.rows = [_row("JN1")]
    host.detail_status = {"JN1": 500}
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    # Both records survive: JN1 opened tonight, JR99 untouched by the partial board.
    assert [(r.provider_posting_id, r.failed_nights) for r in _pending(engine)] == [
        ("JN1", 1), ("JR99", 1),
    ]


def test_a_late_retry_error_keeps_the_absent_records_drop(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 4 (round 3): the drop decision must not be frozen before the retry
    loop. JR99 is absent from a clean full listing and is processed first; JR10
    is listed and pending, and its retry answers 500. That late error makes the
    snapshot partial, so JR99's record must NOT be deleted — a drop written
    mid-loop (before the error existed) would delete it anyway."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    # Oldest first (the sweep's order): the absent record is visited BEFORE the
    # listed one whose retry fails.
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=3),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR10", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    host = _Host()
    host.rows = [_row("JR10")]  # clean full listing; JR99 absent from it
    host.detail_status = {"JR10": 500}
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets("JR10")) == 1
    assert host.detail_gets("JR99") == []  # a drop candidate is never fetched
    # JR10 counted its failed retry; JR99 rode untouched — not dropped.
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in _pending(engine)] == [
        ("JR10", 2, 500), ("JR99", 1, 500),
    ]


def test_a_guarded_empty_board_drains_no_pending_records(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 4, other half: a complete-but-empty listing the empty-board guard
    refuses must make NO retry fetches at all. A healed posting landing in
    `snapshot.postings` defeats apply's guard (it reads postings as well as
    listed_ids), so every open posting would take a normal miss on evidence the
    guard exists to refuse. Age-bound expiry still applies; nothing else moves."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = []  # degraded empty answer: complete, zero rows, board still holds JR1
    _scan(engine, _settings(tmp_path), host)
    # No detail request was made for JR99, no posting was stored for it, and its
    # record rides untouched; JR1 took no miss, because the empty answer is
    # evidence of nothing.
    assert host.detail_gets("JR99") == []
    assert _posting(engine, company_id, "JR99") is None
    assert [(r.provider_posting_id, r.failed_nights) for r in _pending(engine)] == [("JR99", 1)]
    kept = _posting(engine, company_id, "JR1")
    assert kept is not None and kept.status == "open" and kept.consecutive_missing == 0


def test_a_malformed_stored_url_is_a_failed_try_not_a_board_abort(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 5: a stored externalPath the URL builder cannot even build (a newline)
    raises outside the `FetchFailure` handler and aborted the whole sweep. It is a
    failed try for that record; the next record still heals."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR301", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
        listing={"title": "Bad", "externalPath": "/job/Austin/Role_JR301\nbad",
                 "locationsText": "Austin, TX", "postedOn": TODAY},
    )
    _seed_pending(
        engine, company_id, "JR302", first_seen=t0 - timedelta(days=2) + timedelta(minutes=1),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR7{n}") for n in range(19)]
    host.fail_offsets = {20}
    _scan(engine, _settings(tmp_path), host)
    assert _posting(engine, company_id, "JR302") is not None
    # The malformed record keeps its prior typed status (500 — nothing new was
    # asked, so nothing overwrote it) and counts one more failed night.
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in _pending(engine)] == [
        ("JR301", 2, 500)
    ]


def test_403_is_a_failed_try_not_a_gone_requisition(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation survivor: only 404/410 mean gone. A 403 is a bot-blocker's answer —
    the record stays pending with one more failed night. (Kills the mutation that
    classifies 403 as gone.)"""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}
    host.detail_status = {"JR99": 403}
    _scan(engine, _settings(tmp_path), host)
    assert len(host.detail_gets("JR99")) == 1
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR99", 2, 403)
    ]


def test_a_healed_detail_is_secondhand_liveness_never_a_reopen(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation survivor (workday.py `secondhand`): a healed detail read alone never
    reopens or closes anything. A CLOSED stored posting whose detail heals stays
    closed, keeps its consecutive_missing and death_strikes, and emits no `reopened`
    event — removing `"liveness"` from the heal declaration would reopen it."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR77", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    # The same requisition id already stored CLOSED, carrying miss history a sighting
    # would have reset.
    with engine.begin() as conn:
        result = conn.execute(insert(tables.jobs).values(created_at=t0))
        job_id = int(result.inserted_primary_key[0])  # type: ignore[index]
        insert_posting(
            conn, company_id=company_id, provider_posting_id="JR77", title="Engineer",
            normalized_title="engineer",
            url=f"https://{HOST}/en-US/AcmeCareers/job/Austin/Role_JR77",
            locations_json=["Austin, TX"], remote_policy="onsite",
            first_seen_at=t0 - timedelta(days=30), last_seen_at=t0 - timedelta(days=30),
            status="closed", closed_at=t0 - timedelta(days=5), consecutive_missing=2,
            death_strikes=1, content_hash="seed-JR77", body_text="old body JR77",
            job_id=job_id,
        )
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}  # partial: the drain cannot drop the record either
    _scan(engine, _settings(tmp_path), host)
    healed = _posting(engine, company_id, "JR77")
    assert healed is not None
    assert healed.status == "closed"  # a detail read alone reopens nothing
    assert healed.consecutive_missing == 2
    assert healed.death_strikes == 1
    # The stored row's own last sighting (30 days ago) stands: `liveness` secondhand
    # withholds even the record's sighting write on the UPDATE path, and the
    # record's sightings (two days and one day ago) are nowhere written.
    assert _pending(engine) == []
    with engine.connect() as conn:
        kinds = {
            row.kind
            for row in conn.execute(select(tables.posting_events.c.kind)).all()
        }
    assert "reopened" not in kinds


def test_a_healed_posting_keeps_distinct_first_and_last_sightings(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation survivor (`_pending_last_seen_at`): a healed posting's last_seen_at is
    the record's LAST listing sighting, not its first. The sightings differ by days
    here, which is what the earlier identical-timestamp assertions could not see."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    first_seen = t0 - timedelta(days=9)
    last_seen = t0 - timedelta(days=3)
    _seed_pending(
        engine, company_id, "JR99", first_seen=first_seen, last_seen=last_seen,
        last_tried=t0 - timedelta(days=4),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}
    _scan(engine, _settings(tmp_path), host)
    healed = _posting(engine, company_id, "JR99")
    assert healed is not None
    assert healed.first_seen_at == first_seen
    assert healed.last_seen_at == last_seen


def test_reconcile_drops_only_the_owning_company(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation survivor (`store/pending_details.py` company predicate): dropping one
    company's healed record must not delete another company's record for the same
    provider_posting_id."""
    from boardwatch.core.models import PendingDetailOutcome
    from boardwatch.store.pending_details import reconcile_pending

    company_id = _company(engine)
    with engine.begin() as conn:
        other_id = int(
            conn.execute(
                insert(tables.companies).values(
                    name="Other", provider="workday",
                    slug="globex.wd5.myworkdayjobs.com/acme/GlobexCareers",
                    source="user", watched=True,
                )
            ).inserted_primary_key[0]  # type: ignore[index]
        )
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(engine, company_id, "JR99", first_seen=t0)
    _seed_pending(engine, other_id, "JR99", first_seen=t0)
    healed = PendingDetailOutcome(
        provider_posting_id="JR99", listing=_row("JR99"), kind="failed",
        first_seen_at=t0, last_seen_at=t0, failed_nights=1,
        last_tried_at=t0, last_status=200, disposition="healed",
    )
    with engine.begin() as conn:
        reconcile_pending(conn, company_id, (healed,))
    with engine.connect() as conn:
        owners = {
            int(r.company_id)
            for r in conn.execute(select(tables.pending_details.c.company_id)).all()
        }
    assert owners == {other_id}


def test_an_ordinary_parse_failure_still_records_a_pending_outcome(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up: a new row whose detail FETCHES 200 but whose parse fails (no title
    anywhere) is a failed try with a pending outcome — before the fix it produced an
    error line and no outcome, so the row was lost to the pending mechanism."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    host.rows = [_row("JR88", title="")]
    host.detail_payloads = {"JR88": {"jobPostingInfo": {"title": ""}}}
    _scan(engine, _settings(tmp_path), host)
    assert _posting(engine, company_id, "JR88") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR88", 1, 200)
    ]


# Follow-up (age expiry on listing failure): a board that cannot be listed at all
# still has its aged records expired by the sweep's own read of the stored rows.
# The full-sweep drop stays listing-gated; expiry is not. This lives in
# `test_migration_pending_details.py`'s sibling below, next to the `_fetch_board`
# failure exits it defends.


def test_the_acceptance_replay_reads_its_listing_offset(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up: the acceptance replay now asserts the night-2 listing's offset
    walk, proving R was retried from the stored row and not by paging the listing
    to it. (Offsets are recorded by the fake host; see `_Host.offsets`.)"""
    from datetime import date

    company_id = _company(engine)
    slot = sweep_slots([(company_id, 1)], 7)[company_id]
    day1 = date(2026, 12, 10)
    while day1.toordinal() % 7 == slot or (day1 + timedelta(days=1)).toordinal() % 7 == slot:
        day1 += timedelta(days=1)
    night1 = datetime.combine(day1, datetime.min.time()).replace(hour=10)
    clock = _Clock(night1)
    _pin_clock(monkeypatch, clock)
    host = _Host()
    settings = _settings(tmp_path, armed=("workday",))
    known = [f"JR{n}" for n in range(1, 85)]
    host.rows = [_row(pid, posted=TODAY if i < 20 else OLD) for i, pid in enumerate(known)]
    host.rows.append(_row("JR99", posted=OLD))
    host.detail_status = {"JR99": 500}
    _scan(engine, _settings(tmp_path, armed=("workday",)), host)
    assert _pending(engine)[0].provider_posting_id == "JR99"
    with engine.begin() as conn:
        conn.execute(
            insert(tables.board_windows).values(
                company_id=company_id, board_url=LIST_URL,
                gate_key=LISTING_GATE_OFF_KEY, released_through=night1, swept_through=night1,
            )
        )
    clock.now = night1 + timedelta(days=1)
    host.rows = [_row("JR200", posted=TODAY)] + [
        _row(pid, posted=TODAY if i < 19 else OLD) for i, pid in enumerate(known)
    ] + [_row("JR99", posted=OLD)]
    host.detail_status = {}
    _scan(engine, settings, host)
    # Night 2 read offsets 0..40 (three pages) and stopped by the head rule before
    # R's page (offset 80): R healed from its stored row, not from the listing.
    assert host.listing_offsets() == [0, 20, 40]
    assert _posting(engine, company_id, "JR99") is not None
    assert _pending(engine) == []


def test_a_second_board_does_not_share_the_first_boards_pending_cap(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up: pending records are per-company. Two boards (two tenants, two
    hosts) each retry their own records under their own cap; one board's heal never
    drops the other's record."""
    other_host = "globex.wd5.myworkdayjobs.com"
    other_slug = f"{other_host}/acme/GlobexCareers"
    company_id = _company(engine)
    with engine.begin() as conn:
        other_id = int(
            conn.execute(
                insert(tables.companies).values(
                    name="Globex", provider="workday", slug=other_slug,
                    source="user", watched=True,
                )
            ).inserted_primary_key[0]  # type: ignore[index]
        )
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, other_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    # The other board's open row, so its empty-board guard does not refuse it.
    with engine.begin() as conn:
        result = conn.execute(insert(tables.jobs).values(created_at=t0))
        job_id = int(result.inserted_primary_key[0])  # type: ignore[index]
        insert_posting(
            conn, company_id=other_id, provider_posting_id="JR1", title="Engineer",
            normalized_title="engineer",
            url=f"https://{other_host}/en-US/GlobexCareers/job/Austin/Role_JR1",
            locations_json=["Austin, TX"], remote_policy="onsite",
            first_seen_at=t0, last_seen_at=t0, status="open", consecutive_missing=0,
            content_hash="seed-other-JR1", body_text="seed body other JR1", job_id=job_id,
        )
    acme, globex = _Host(), _Host()
    acme.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    acme.fail_offsets = {20}
    globex.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    globex.fail_offsets = {20}
    settings = _settings(tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=acme.handler)
        mock.route(host=other_host).mock(side_effect=globex.handler)
        run_scan(engine, settings, finish=False)
    assert _posting(engine, company_id, "JR99") is not None
    assert _posting(engine, other_id, "JR99") is not None
    assert _pending(engine) == []


# --- T354 follow-ups (a)/(b)/(d) -------------------------------------------------
#
# (a) a listed pending row's sighting must advance even when every ordinary detail
#     fails (the failed snapshot returns before the retry sweep) and when the retry
#     sweep's own deadline breaks it early. (b) a listed row whose path moved is
#     fetched at tonight's path. (d) the two named arms: age expiry while the board's
#     listing fails, and the deadline-break arm leaving unattempted records intact.
#     The cap/budget arm below is a CONTROL: it passed on the base and must still.


def test_a_listed_pending_row_advances_its_sighting_when_every_detail_fails(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up (a), all-details-failed arm: the one new row's detail 500s, so the
    board is `failed` and the retry sweep never runs — yet JR99, listed tonight,
    still takes tonight's sighting (deferred: counters unchanged, no posting
    created), and the new row's own failed record is still written."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    host = _Host()
    host.rows = [_row("JN1"), _row("JR99")]
    host.detail_status = {"JN1": 500}
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []  # the sweep never ran; nothing was asked
    assert _posting(engine, company_id, "JR99") is None  # never a posting w/o a detail
    pend = {r.provider_posting_id: r for r in _pending(engine)}
    assert set(pend) == {"JN1", "JR99"}
    assert pend["JN1"].failed_nights == 1 and pend["JN1"].last_seen_at == t0
    assert pend["JR99"].failed_nights == 1  # unchanged: sighting only, never a try
    assert pend["JR99"].last_tried_at == t0 - timedelta(days=1)
    assert pend["JR99"].last_seen_at == t0


def _changed_path_row(pid: str) -> dict[str, Any]:
    """The same requisition id tonight, under a moved location segment."""
    return {
        "title": "Engineer",
        "externalPath": f"/job/Dallas/Role_{pid}",
        "locationsText": "Dallas, TX",
        "postedOn": TODAY,
    }


def test_a_pending_row_listed_under_a_moved_path_is_fetched_at_tonights_path(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up (b): JR99's stored path is Austin, tonight's listing names the
    same id under Dallas. The retry must fetch Dallas (the stored Austin path
    answers 404), heal from it, and never read the stale-path 404 as gone."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _changed_path_row("JR99")]
    host.fail_offsets = {20}  # partial: the drain cannot be what keeps or drops it
    # The detail answer is keyed by the LAST url token, so the Austin/Dallas
    # distinction is scripted by path instead: the stale path answers gone.
    orig_handler = host.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/job/Austin/" in str(request.url):
            return httpx.Response(404)
        return orig_handler(request)

    host.requests.clear()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=handler)
        run_scan(engine, _settings(tmp_path), finish=False)
    gets = host.detail_gets("JR99")
    assert len(gets) == 1 and "/job/Dallas/" in gets[0]
    assert _pending(engine) == []
    healed = _posting(engine, company_id, "JR99")
    assert healed is not None
    # The stored URL is the detail's own externalUrl, which the fake host serves
    # from the OLD Austin path; tonight's path is what the fetch proved, so the
    # heal's payload (posting_blobs.raw's listed row) carries Dallas instead:
    with engine.connect() as conn:
        raw_payload = conn.execute(
            select(tables.posting_blobs.c.raw)
            .join(tables.postings, tables.postings.c.id == tables.posting_blobs.c.posting_id)
            .where(tables.postings.c.provider_posting_id == "JR99")
        ).scalar_one()
    assert "/job/Dallas/Role_JR99" in str(raw_payload)
    assert healed.last_seen_at == t0  # tonight's listing sighting, not the stored one


def test_an_unlisted_pending_row_still_retries_at_its_stored_path(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up (b), control half: a record NOT listed tonight has no tonight
    path, so it is fetched at its stored path exactly as before."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}  # partial, and JR99 is not on the page that was read
    _scan(engine, _settings(tmp_path), host)
    gets = host.detail_gets("JR99")
    assert len(gets) == 1 and "/job/Austin/Role_JR99" in gets[0]
    assert _posting(engine, company_id, "JR99") is not None
    assert _pending(engine) == []


def test_age_expiry_still_drops_a_record_while_the_listings_fail_for_nights(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up (d)(1): the board's listing FAILS (offset 0 answers 500) for
    nights in a row; age expiry is a fact about the record, not the listing, so
    at 14 days the record still drops — with no detail ask and no posting."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0 + timedelta(days=14))
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0, failed_nights=4,
        last_tried=t0 + timedelta(days=7),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1")]
    host.fail_offsets = {0}  # the listing itself fails: no inventory, no sweep
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR99") == []
    assert _pending(engine) == []
    assert _posting(engine, company_id, "JR99") is None


def test_the_retry_deadline_break_leaves_every_unattempted_record_intact(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up (d)(2) + (a) deadline arm: the retry sweep's board deadline
    breaks BEFORE its second record. The attempted record heals; the listed
    unattempted record keeps its counters and takes tonight's sighting only;
    the unlisted unattempted record rides completely untouched — no drop, no
    failed night."""
    import time as _time

    from boardwatch.core.politeness import Fetcher
    from boardwatch.providers.workday import WorkdayProvider

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    # Oldest first (the sweep's order: first_seen_at, then id): JR89 heals
    # first, then the deadline breaks the sweep before listed JR90 and
    # unlisted JR92 — neither asked.
    _seed_pending(
        engine, company_id, "JR89", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR90", first_seen=t0 - timedelta(days=2) + timedelta(minutes=1),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR92", first_seen=t0 - timedelta(days=2) + timedelta(minutes=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    # JR1 and the JR5n fillers are known (never detail fetches); JN1 is the
    # board's own new row whose detail lands first, so `kept` is true when the
    # sweep's deadline breaks it. The full first page + failing offset 20 makes
    # the listing partial, so no record is a sweep-drop candidate.
    fillers = [f"JR5{n}" for n in range(17)]
    host.rows = [_row("JR1"), _row("JN1"), _row("JR90")] + [_row(pid) for pid in fillers]
    host.fail_offsets = {20}  # JR90 listed; JR89/JR92 are not

    fetcher = Fetcher(_settings(tmp_path))
    request = __import__("boardwatch.core.models", fromlist=["BoardRequest"]).BoardRequest(
        provider="workday", slug=SLUG, url=LIST_URL,
        known_posting_ids=frozenset({"JR1", *fillers}), detail_budget=500,
        pending_details=(
            __import__(
                "boardwatch.store.pending_details", fromlist=["load_pending_details"]
            ).load_pending_details(engine, company_id)
        ),
    )
    orig_handler = host.handler

    orig_fits = fetcher.request_fits_board_deadline
    checks = {"n": 0}

    def fits_but_cut_after_first_retry() -> bool:
        # In this scenario `request_fits_board_deadline` is only consulted by
        # the retry sweep (the ordinary detail passes with nothing kept yet,
        # and the unsplit pager does not watch the deadline): check 1 is
        # JR89's and passes; run the clock out at check 2, so the sweep
        # breaks before JR90/JR92 are asked.
        checks["n"] += 1
        if checks["n"] >= 2:
            deadline_clock.at = _time.monotonic() - 1000.0
        return orig_fits()

    def handler(request: httpx.Request) -> httpx.Response:
        return orig_handler(request)

    with fetcher.under_deadline(_time.monotonic() + 1000.0, 1000.0) as deadline_clock:
        monkeypatch.setattr(fetcher, "request_fits_board_deadline", fits_but_cut_after_first_retry)
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host=HOST).mock(side_effect=handler)
            snapshot = WorkdayProvider().fetch_board(fetcher, request)
    assert host.detail_gets("JR89") != []
    assert host.detail_gets("JR90") == [] and host.detail_gets("JR92") == []
    assert "deferred to the next scan" in (snapshot.error or "")
    outcomes = {o.provider_posting_id: o for o in snapshot.pending_outcomes}
    assert outcomes["JR89"].disposition == "healed"
    assert outcomes["JR90"].disposition == "deferred"
    assert outcomes["JR90"].last_seen_at == t0 and outcomes["JR90"].failed_nights == 1
    assert "JR92" not in outcomes  # unattempted and unlisted: no outcome at all
    assert _posting(engine, company_id, "JR89") is None  # snapshot not applied here


def _moved_path_handler(host: _Host, *, dallas_status: int) -> Any:
    """`host.handler` wrapped so the Dallas detail answers `dallas_status`
    while the stored Austin path stays live (200). The fake host keys details
    by the last URL token, so the Austin/Dallas distinction is scripted here,
    by path."""
    orig_handler = host.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/job/Dallas/" in str(request.url):
            host.requests.append((request.method, str(request.url)))
            return httpx.Response(dallas_status)
        return orig_handler(request)

    return handler


def _scan_with_handler(
    engine: Engine, settings: Settings, host: _Host, handler: Any
) -> None:
    host.requests.clear()
    host.offsets.clear()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=handler)
        run_scan(engine, settings, finish=False)


@pytest.mark.parametrize("gone_status", [404, 410])
def test_a_listed_record_is_never_dropped_gone_by_a_tonight_path_answer(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone_status: int
) -> None:
    """Fix round 1, BLOCKER (breaker 2 B1): JR99 is listed tonight under a moved
    Dallas path whose detail answers 404/410, while its stored Austin path is
    live. The board lists the id tonight, so the gone-shaped answer is a FAILED
    try (failed_nights+1, typed status kept), never a `gone` drop: the record
    survives, sighted tonight, carrying tonight's (Dallas) listing row."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _changed_path_row("JR99")]
    host.fail_offsets = {20}  # partial: the drain cannot be what keeps or drops it
    _scan_with_handler(
        engine, _settings(tmp_path), host, _moved_path_handler(host, dallas_status=gone_status)
    )
    gets = host.detail_gets("JR99")
    assert len(gets) == 1 and "/job/Dallas/" in gets[0]
    assert _posting(engine, company_id, "JR99") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR99", 2, gone_status)
    ]
    assert pend[0].last_seen_at == t0
    with engine.connect() as conn:
        stored = conn.execute(
            text(
                "SELECT listing_json FROM pending_details"
                " WHERE provider_posting_id = 'JR99'"
            )
        ).scalar_one()
    assert "/job/Dallas/Role_JR99" in str(stored)


def test_a_duplicate_listed_id_whose_tonight_row_404s_does_not_drop_the_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 1, BLOCKER (breaker 2 B2): tonight lists JR99 twice — Austin
    (live) then Dallas (404). `by_id` is last-row-wins, so tonight's row is
    Dallas; its 404 must not drop the record either (the id is listed tonight).
    Survival is the requirement; healing from the Austin duplicate is not."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99"), _changed_path_row("JR99")]
    host.fail_offsets = {20}  # partial: the drain cannot be what keeps or drops it
    _scan_with_handler(
        engine, _settings(tmp_path), host, _moved_path_handler(host, dallas_status=404)
    )
    assert _posting(engine, company_id, "JR99") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights, r.last_status) for r in pend] == [
        ("JR99", 2, 404)
    ]
    assert pend[0].last_seen_at == t0


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(500, id="status-500"),
        pytest.param("malformed", id="malformed-200"),
    ],
)
def test_a_failed_retry_of_a_listed_record_persists_tonights_listing_row(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Any
) -> None:
    """Fix round 1, MINOR (breaker 1 B1): JR99's moved Dallas retry FAILS (500,
    or a 200 with no evidence). Tonight's Dallas listing row is persisted in the
    record — as the deferred/cooldown arms already do — so a later unlisted
    night retries the current path, not the stale Austin one (breaker 1 B2)."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _changed_path_row("JR99")]
    host.fail_offsets = {20}  # partial: the drain cannot be what keeps or drops it
    if failure == "malformed":
        host.detail_payloads = {"JR99": {"errorCode": "maintenance"}}
    else:
        host.detail_status = {"JR99": 500}
    _scan(engine, _settings(tmp_path), host)
    gets = host.detail_gets("JR99")
    assert len(gets) == 1 and "/job/Dallas/" in gets[0]
    assert _posting(engine, company_id, "JR99") is None
    pend = _pending(engine)
    assert [(r.provider_posting_id, r.failed_nights) for r in pend] == [("JR99", 2)]
    assert pend[0].last_seen_at == t0
    with engine.connect() as conn:
        stored = conn.execute(
            text(
                "SELECT listing_json FROM pending_details"
                " WHERE provider_posting_id = 'JR99'"
            )
        ).scalar_one()
    assert "/job/Dallas/Role_JR99" in str(stored)


def test_an_aged_unlisted_record_expires_on_the_all_failed_board(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 1, MINOR (breaker 1 B3): an UNLISTED record at the 14-day bound
    expires on the all-details-failed board too — expiry is a fact about the
    record's age, not the listing, as the listing-failure and in-loop arms
    already do. No detail ask, no posting, sibling records untouched."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR88", first_seen=t0 - timedelta(days=14),
        failed_nights=4, last_tried=t0 - timedelta(days=7),
    )
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    host = _Host()
    host.rows = [_row("JN1"), _row("JR99")]  # JR88 unlisted; JN1's detail fails
    host.detail_status = {"JN1": 500}
    _scan(engine, _settings(tmp_path), host)
    assert host.detail_gets("JR88") == []
    assert _posting(engine, company_id, "JR88") is None
    pend = {r.provider_posting_id: r for r in _pending(engine)}
    assert "JR88" not in pend  # expired at the bound, listed or not
    assert pend["JR99"].failed_nights == 1 and pend["JR99"].last_seen_at == t0


def test_an_aged_unlisted_record_expires_on_the_deadline_cut_board(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 1, MINOR (breaker 1 B3), deadline arm: the sweep's deadline
    breaks at its FIRST askable record, before the aged unlisted record sorts
    into view, yet the aged record still expires — expiry is a fact about the
    record, not about how far the sweep got.

    Reachability: the sweep is oldest-first, so an aged (>=14d) record sorts
    before any younger healable one and expires in-loop. The cut tail is
    therefore reached only when every record before the aged one is
    unaskable without a deadline check — here a clean full sweep makes the
    aged record a drop CANDIDATE in-loop (collected, never fetched, age
    check skipped), and the first askable record behind it breaks on the
    deadline. The candidate set must not swallow the expiry: the tail
    expires the aged candidate instead of dropping it."""
    import time as _time

    from boardwatch.core.politeness import Fetcher
    from boardwatch.providers.workday import WorkdayProvider

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    # JR86: aged, unlisted — on a clean sweep it collects as a drop candidate
    # BEFORE its age check runs. JR90: listed, askable — the deadline breaks
    # on it. JR91: listed, after the cut — sighting via the cut tail.
    _seed_pending(
        engine, company_id, "JR86", first_seen=t0 - timedelta(days=14),
        failed_nights=4, last_tried=t0 - timedelta(days=7),
    )
    _seed_pending(
        engine, company_id, "JR90", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR91", first_seen=t0 - timedelta(days=2) + timedelta(minutes=5),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    # Clean complete listing (short page, no errors): JR86 is unlisted, so
    # swept_in_full makes it a drop candidate; JN1 is the board's own new row
    # (detail lands, so `kept` holds when the sweep deadline breaks).
    host.rows = [_row("JR1"), _row("JN1"), _row("JR90"), _row("JR91")]

    fetcher = Fetcher(_settings(tmp_path))
    request = __import__("boardwatch.core.models", fromlist=["BoardRequest"]).BoardRequest(
        provider="workday", slug=SLUG, url=LIST_URL,
        known_posting_ids=frozenset({"JR1"}), detail_budget=500,
        pending_details=(
            __import__(
                "boardwatch.store.pending_details", fromlist=["load_pending_details"]
            ).load_pending_details(engine, company_id)
        ),
    )
    orig_handler = host.handler
    orig_fits = fetcher.request_fits_board_deadline
    checks = {"n": 0}

    def fits_but_cut_at_first_askable() -> bool:
        # Only the sweep consults this here, and its first consultation is on
        # JR90 (JR86 collected as a candidate without asking): run the clock
        # out at once, so the sweep breaks before JR90/JR91 are asked.
        checks["n"] += 1
        deadline_clock.at = _time.monotonic() - 1000.0
        return orig_fits()

    with fetcher.under_deadline(_time.monotonic() + 1000.0, 1000.0) as deadline_clock:
        monkeypatch.setattr(
            fetcher, "request_fits_board_deadline", fits_but_cut_at_first_askable
        )
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host=HOST).mock(side_effect=lambda r: orig_handler(r))
            snapshot = WorkdayProvider().fetch_board(fetcher, request)
    assert host.detail_gets("JR86") == []
    assert host.detail_gets("JR90") == [] and host.detail_gets("JR91") == []
    assert "deferred to the next scan" in (snapshot.error or "")
    outcomes = {o.provider_posting_id: o for o in snapshot.pending_outcomes}
    # The aged candidate expires (never a drop on a cut board); the listed
    # records after the cut take tonight's sighting only.
    assert outcomes["JR86"].disposition == "expired"
    assert outcomes["JR90"].disposition == "deferred"
    assert outcomes["JR90"].last_seen_at == t0 and outcomes["JR90"].failed_nights == 1
    assert outcomes["JR91"].disposition == "deferred"
    assert outcomes["JR91"].last_seen_at == t0 and outcomes["JR91"].failed_nights == 1


def test_an_aged_unlisted_record_expires_even_when_a_later_retry_errors(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 2, defect 1 (Codex): JR86 is 14 days old and unlisted on an
    otherwise clean full sweep, so it collects as a drop candidate BEFORE its
    age check; JR90 (listed, visited later) then answers 500, which suppresses
    the drop — and the aged record must still expire, not ride past its bound.
    Expiry runs first, whatever happens to the drop."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR86", first_seen=t0 - timedelta(days=14),
        failed_nights=4, last_tried=t0 - timedelta(days=7),
    )
    _seed_pending(
        engine, company_id, "JR90", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    host = _Host()
    host.rows = [_row("JR90")]  # clean complete listing; JR86 unlisted
    host.detail_status = {"JR90": 500}  # the late error that suppresses the drop
    _scan(engine, _settings(tmp_path), host)
    assert _posting(engine, company_id, "JR86") is None
    pend = {r.provider_posting_id: r for r in _pending(engine)}
    assert "JR86" not in pend  # expired at the bound, not saved by the error
    assert pend["JR90"].failed_nights == 2 and pend["JR90"].last_status == 500


def test_a_stripped_listed_heal_carries_a_deferred_outcome(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 2, defect 2 (Codex), snapshot level: a board the hard deadline
    cuts discards its postings, so a `healed` outcome must not delete the
    record. But a stripped heal of a record LISTED tonight still owes tonight's
    sighting and listing row — the verdict carries a `deferred` outcome
    (counters unchanged) instead of nothing. An unlisted stripped heal carries
    nothing, exactly as today; `dropped` stays stripped."""
    from boardwatch.core.models import BoardSnapshot, PendingDetailOutcome
    from boardwatch.scan.workers import board_deadline_snapshot

    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)

    def outcome(pid: str, disposition: str, listing: dict[str, Any]) -> PendingDetailOutcome:
        return PendingDetailOutcome(
            provider_posting_id=pid, listing=listing, kind="failed",
            first_seen_at=t0 - timedelta(days=2), last_seen_at=t0,
            failed_nights=1, last_tried_at=t0, last_status=200,
            disposition=disposition,  # type: ignore[arg-type]
        )

    snapshot = BoardSnapshot(
        status="partial", postings=[], url=LIST_URL, error="late error",
        listed_ids=frozenset({"JR99"}),
        pending_outcomes=(
            outcome("JR99", "healed", _changed_path_row("JR99")),  # listed tonight
            outcome("JR98", "healed", _row("JR98")),  # unlisted tonight
            outcome("JR97", "dropped", _row("JR97")),
        ),
    )
    verdict = board_deadline_snapshot(LIST_URL, 30.0, counts_from=snapshot)
    assert verdict.status == "failed" and verdict.postings == []
    carried = {o.provider_posting_id: o for o in verdict.pending_outcomes}
    assert set(carried) == {"JR99"}  # unlisted heal + dropped stay stripped
    deferred = carried["JR99"]
    assert deferred.disposition == "deferred"
    assert deferred.listing["externalPath"] == "/job/Dallas/Role_JR99"
    assert deferred.last_seen_at == t0 and deferred.failed_nights == 1
    assert deferred.first_seen_at == t0 - timedelta(days=2)


def test_a_stripped_listed_heal_survives_to_retry_at_tonights_path(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix round 2, defect 2 (Codex), end-to-end over two nights: night 1 the
    Dallas detail heals JR99 but the board deadline cuts the board, so the
    posting is discarded and the verdict must carry JR99 `deferred` with
    tonight's Dallas row. Night 2 JR99 is unlisted on a partial listing, its
    stored Austin path answers 404 and Dallas is live: fetched at Dallas, the
    record survives and heals — never `gone` at the stale path."""
    from boardwatch.core.models import BoardRequest
    from boardwatch.core.politeness import Fetcher
    from boardwatch.providers.workday import WorkdayProvider
    from boardwatch.scan.workers import board_deadline_snapshot
    from boardwatch.store.pending_details import load_pending_details

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _changed_path_row("JR99")]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/job/Austin/Role_JR99" in str(request.url):
            return httpx.Response(404)  # the stale stored path is dead
        return host.handler(request)

    fetcher = Fetcher(_settings(tmp_path))
    request = BoardRequest(
        provider="workday", slug=SLUG, url=LIST_URL,
        known_posting_ids=frozenset({"JR1"}), detail_budget=500,
        pending_details=load_pending_details(engine, company_id),
    )
    # Night 1: the provider heals JR99 at Dallas, then the hard deadline cuts
    # the board — the cap verdict discards the posting and must carry JR99
    # deferred with tonight's row instead of a stripped heal.
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=handler)
        provider_snapshot = WorkdayProvider().fetch_board(fetcher, request)
    assert [p.provider_posting_id for p in provider_snapshot.postings] == ["JR99"]
    verdict = board_deadline_snapshot(LIST_URL, 30.0, counts_from=provider_snapshot)
    assert verdict.status == "failed" and verdict.postings == []
    carried = {o.provider_posting_id: o for o in verdict.pending_outcomes}
    assert carried["JR99"].disposition == "deferred"
    assert carried["JR99"].listing["externalPath"] == "/job/Dallas/Role_JR99"
    with engine.begin() as conn:
        from boardwatch.store.pending_details import reconcile_pending

        reconcile_pending(conn, company_id, verdict.pending_outcomes)
    assert _posting(engine, company_id, "JR99") is None  # discarded with the board

    # Night 2 (+1d): JR99 unlisted on a partial listing (page 2 fails), so the
    # sweep-drain cannot drop it; its persisted Dallas path is live.
    clock.now = t0 + timedelta(days=1)
    host.rows = [_row("JR1")] + [_row(f"JR5{n}") for n in range(19)]
    host.fail_offsets = {20}
    with engine.begin() as conn:
        from boardwatch.store.pending_details import reconcile_pending as _rec  # noqa: F401
        stored = conn.execute(
            text("SELECT listing_json FROM pending_details WHERE provider_posting_id='JR99'")
        ).scalar_one()
    assert "/job/Dallas/Role_JR99" in str(stored)
    _scan_with_handler(engine, _settings(tmp_path), host, handler)
    gets = host.detail_gets("JR99")
    assert len(gets) == 1 and "/job/Dallas/" in gets[0]
    assert _posting(engine, company_id, "JR99") is not None
    assert _pending(engine) == []


def test_the_per_night_cap_still_leaves_unattempted_listed_records_deferred(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONTROL (follow-up battery): the 20-per-night cap arm — 21 listed pending
    rows, 20 asked, the 21st deferred with tonight's sighting and its counters
    unchanged. Passed on the base; this pins it against the follow-up edits."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    for n in range(100, 121):
        _seed_pending(
            engine, company_id, f"JR{n}",
            first_seen=t0 - timedelta(days=2) + timedelta(minutes=n),
            last_tried=t0 - timedelta(days=1),
        )
    host = _Host()
    host.rows = [_row(f"JR{n}") for n in range(100, 121)]
    # No page failure: the listing is complete (21 rows, short second page), so
    # only the 20-per-night cap — not a partial board — leaves the 21st unasked.
    _scan(engine, _settings(tmp_path, budget=50), host)
    assert len(host.detail_gets()) == 20
    pend = {r.provider_posting_id: r for r in _pending(engine)}
    assert set(pend) == {"JR120"}
    assert pend["JR120"].failed_nights == 1 and pend["JR120"].last_seen_at == t0


# --- T354e: the run funnel reports the pending-detail retry -------------------
#
# Expected values below come from the FIXTURE (which seeded records, which
# answers the fake host is scripted to give), written before the code ran:
#   JR80  listed, heals   (detail 200)                  -> healed, 1 retry GET
#   JR81  listed, fails   (detail 500)                  -> failed, 1 retry GET
#   JR82  listed, 404     (tonight's path)              -> failed, 1 retry GET
#         (a listed 404 is never `gone` — workday's sweep)
#   JR86  UNLISTED, 404   (partial board: no drop)      -> gone, 1 retry GET
#   JR83  in cooldown  (3 failed nights, tried yesterday) -> no GET, no outcome
#   JR84  aged 20 days -> expired, no GET
#   JR85  unlisted, partial board, detail 500 in cooldown -> no GET, no outcome
#         (an unlisted record the sweep reaches WOULD be fetched on a partial
#         board, so JR85 is put in cooldown to stay untouched, like JR83)
# JR83 is seeded in cooldown and unlisted, so tonight's scan writes it NO
# outcome at all: it survives untouched (the open count below includes it).
# retry_gets = 3 (JR80, JR81, JR82), healed = 1, so requests_per_recovered = 3.0.
# Open afterwards: JR81 (failed) + JR83 (untouched) = 2, read from the table.
#
# JR80/JR81/JR82 are LISTED tonight: on a clean full sweep an unlisted record
# is a drop candidate and is never asked (workday.py's sweep arms), so to be
# retried a record must be on tonight's listing. JR82 then answers 404 on
# tonight's path, which is a failed try, never `gone` — so the `gone` arm is
# exercised by JR82's sibling instead: JR86, also fetched and answering 404
# while unlisted, is the fixture's `gone`. Wait — JR86 cannot ride the same
# clean sweep: on one, unlisted records drop before any fetch. The `gone`
# outcome needs a NON-clean board (a listing page that failed), which is
# `test_a_gone_answer_drops_the_record`'s shape. Rather than mix boards, this
# fixture uses the partial shape (the gone test's page failure): the board
# turns partial, nothing drops by sweep, and JR85 (unlisted) is NOT dropped —
# so `dropped` here is 0 and JR85 survives, giving open = JR81 + JR83 + JR85
# + JR86 = 4. The dropped arm is pinned by
# `test_a_full_sweep_that_no_longer_lists_the_id_drops_the_record` for the
# mechanism; here it is asserted 0 with its reason stated, not silently.
_FUNNEL_EXPECTED = {
    "healed": 1, "failed": 2, "deferred": 0, "gone": 1, "expired": 1,
    "dropped": 0, "retry_gets": 4, "open": 4,
}


def _seed_funnel_night(engine: Engine, company_id: int, t0: datetime) -> None:
    """Six pending records, one per disposition arm, oldest first (sweep order)."""
    _seed_pending(
        engine, company_id, "JR80", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR81", first_seen=t0 - timedelta(days=2) + timedelta(minutes=1),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR82", first_seen=t0 - timedelta(days=2) + timedelta(minutes=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR83", first_seen=t0 - timedelta(days=3),
        failed_nights=3, last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR84", first_seen=t0 - timedelta(days=20),
        failed_nights=4, last_tried=t0 - timedelta(days=13),
    )
    _seed_pending(
        engine, company_id, "JR85", first_seen=t0 - timedelta(days=3) + timedelta(minutes=3),
        failed_nights=3, last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR86", first_seen=t0 - timedelta(days=2) + timedelta(minutes=4),
        last_tried=t0 - timedelta(days=1),
    )


def _funnel_host() -> _Host:
    """The fixture night: JR1 known open; JR80/JR81/JR82 listed (heals, fails,
    404s on tonight's path); JR86 unlisted and answering 404; the second page
    fails, so the board is partial and drops nothing by sweep."""
    host = _Host()
    host.rows = [_row("JR1"), _row("JR80"), _row("JR81"), _row("JR82")] + [
        _row(f"JR5{n}") for n in range(16)
    ]
    host.fail_offsets = {20}  # partial: the drain cannot drop the unlisted records
    host.detail_status = {"JR81": 500, "JR82": 404, "JR86": 404}
    return host


def test_the_scan_counts_each_pending_disposition_and_the_retry_gets(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T354e: one run's funnel counts, from the fixture's known outcomes (see the
    block above). `open` is verified against the TABLE, not the tally."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_funnel_night(engine, company_id, t0)
    _seed_open(engine, company_id, "JR1", t0)
    for n in range(16):
        _seed_open(engine, company_id, f"JR5{n}", t0)
    host = _funnel_host()
    summary = _scan(engine, _settings(tmp_path), host)

    assert summary.pending_healed == _FUNNEL_EXPECTED["healed"]
    assert summary.pending_failed == _FUNNEL_EXPECTED["failed"]
    assert summary.pending_deferred == _FUNNEL_EXPECTED["deferred"]
    assert summary.pending_gone == _FUNNEL_EXPECTED["gone"]
    assert summary.pending_expired == _FUNNEL_EXPECTED["expired"]
    assert summary.pending_dropped == _FUNNEL_EXPECTED["dropped"]
    assert summary.pending_retry_gets == _FUNNEL_EXPECTED["retry_gets"]
    # The open count from a DIFFERENT path than the tally: the table itself.
    assert summary.pending_open == _FUNNEL_EXPECTED["open"]
    assert len(_pending(engine)) == _FUNNEL_EXPECTED["open"]
    # And the GETs the fake tenant actually saw for pending rows: the same four.
    assert sorted(u.rsplit("_", 1)[-1] for u in host.detail_gets()) == [
        "JR80", "JR81", "JR82", "JR86",
    ]


def test_the_funnel_renders_the_pending_counts_and_the_ratio(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T354e: `scan.pending_details` in the JSON half and a plain-text line in
    the markdown half, the same way the other scan counts render. The ratio is
    requests_per_recovered = retry_gets / healed = 4 / 1 = 4.0."""
    from boardwatch.reports.run_funnel import PendingDetailReport

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_funnel_night(engine, company_id, t0)
    _seed_open(engine, company_id, "JR1", t0)
    for n in range(16):
        _seed_open(engine, company_id, f"JR5{n}", t0)
    summary = _scan(engine, _settings(tmp_path), _funnel_host())

    pending = PendingDetailReport(
        healed=summary.pending_healed,
        failed=summary.pending_failed,
        deferred=summary.pending_deferred,
        gone=summary.pending_gone,
        expired=summary.pending_expired,
        dropped=summary.pending_dropped,
        retry_gets=summary.pending_retry_gets,
        open=summary.pending_open or 0,
    )
    assert pending.requests_per_recovered == 4.0
    data = funnel_to_dict(_funnel_of(pending))
    assert data["scan"]["pending_details"] == {
        **_FUNNEL_EXPECTED, "requests_per_recovered": 4.0,
    }
    markdown = funnel_to_markdown(_funnel_of(pending))
    assert "1 pending detail(s) healed on 4 retry request(s)" in markdown, markdown
    assert "(4.0 request(s) per recovered JD)" in markdown, markdown


def _funnel_of(pending: Any) -> Any:
    """The smallest funnel that renders (test_run_funnel_stage_durations' shape)."""
    from boardwatch.eligibility.catalog import load_rules
    from boardwatch.reports.abstain import build_abstain_report
    from boardwatch.reports.run_funnel import RunManifest, build_run_funnel
    from boardwatch.store.run_funnel_queries import CorpusCounts, TailoredArtifactCounts

    return build_run_funnel(
        run_id=1,
        started_at=None,
        finished_at=None,
        manifest=RunManifest(
            code_fingerprint="f", config_hash="c", profile_facts_hash=None,
            profile_row_hash=None, rules_hash=None, status="ok",
            location_filter_mode="soft",
        ),
        scan=ScanContext(ran=True, pending_details=pending),
        corpus=CorpusCounts(
            open_postings=0, evaluated=0, no_current_evaluation=0, by_verdict={},
            judged_this_run=0, cache_hit_prior_run=0, cache_hit_unattributed=0,
        ),
        shortlist=None,
        sources=(),
        leads=(),
        tailor_failed=0,
        tailored_artifacts=TailoredArtifactCounts(rows=0, with_pdf=0),
        marked_applied=0,
        stub_postings=0,
        rewrite_rows=(),
        unattributed_evaluations=0,
        abstain=build_abstain_report(
            load_rules(Path("does-not-exist")), {}, not_applicable_families=frozenset()
        ),
    )


def test_a_run_with_no_heals_reports_no_ratio_never_zero(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T354e: healed == 0 means requests_per_recovered is undefined — `None` in
    the JSON and unwritten in the markdown, never 0. The fixture night still
    made its retry GETs; a 0 would read as "recovered for free"."""
    from boardwatch.reports.run_funnel import PendingDetailReport

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR81", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    for n in range(19):
        _seed_open(engine, company_id, f"JR5{n}", t0)
    host = _Host()
    # JR81 is listed tonight (an unlisted record on a clean sweep drops without
    # a fetch, so it must be listed to be asked); the second page fails, so
    # the board is partial and nothing drops by sweep.
    host.rows = [_row("JR1"), _row("JR81")] + [_row(f"JR5{n}") for n in range(18)]
    host.fail_offsets = {20}
    host.detail_status = {"JR81": 500}  # the one retry fails; nothing heals
    summary = _scan(engine, _settings(tmp_path), host)

    assert summary.pending_healed == 0
    assert summary.pending_retry_gets == 1
    pending = PendingDetailReport(
        healed=summary.pending_healed, failed=summary.pending_failed,
        deferred=summary.pending_deferred, gone=summary.pending_gone,
        expired=summary.pending_expired, dropped=summary.pending_dropped,
        retry_gets=summary.pending_retry_gets, open=summary.pending_open or 0,
    )
    assert pending.requests_per_recovered is None
    data = funnel_to_dict(_funnel_of(pending))
    block = data["scan"]["pending_details"]  # type: ignore[index]
    assert block["requests_per_recovered"] is None
    assert "per recovered JD" not in funnel_to_markdown(_funnel_of(pending))


def test_a_deadline_cut_boards_stripped_heal_counts_as_deferred_not_healed(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T354e: a board its cap cuts keeps no postings, so its `healed` outcome is
    stripped (and a listed one carries `deferred` instead — workers.py). The
    funnel must count what was RECONCILED: the stripped heal is a deferred, and
    the GET it made is still a retry GET."""
    from boardwatch.scan.workers import board_deadline_snapshot
    from boardwatch.store.queries import insert_run

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    original = BoardSnapshot(
        status="partial", postings=[], url=LIST_URL, error="x",
        listed_ids=frozenset({"JR99"}), pending_retry_gets=1,
        pending_outcomes=(
            _outcome("JR99", "healed", t0),
        ),
    )
    cap_verdict = board_deadline_snapshot(LIST_URL, 30.0, counts_from=original)
    assert [o.disposition for o in cap_verdict.pending_outcomes] == ["deferred"]
    summary = ScanSummary()
    from boardwatch.scan.coordinator import _tally_pending

    # Fix round 1 split: GETs fold before the apply (they were sent), the
    # dispositions only after it commits (they reconciled). Mirror that here.
    summary.pending_retry_gets += cap_verdict.pending_retry_gets
    _tally_pending(summary, cap_verdict)
    assert summary.pending_healed == 0
    assert summary.pending_deferred == 1
    assert summary.pending_retry_gets == 1
    # The record survives in the table (a deferred upsert), and no posting exists.
    run_id = insert_run(engine)
    from boardwatch.scan.apply import apply_board

    apply_board(engine, cap_verdict, company_id, run_id)
    assert [r.provider_posting_id for r in _pending(engine)] == ["JR99"]
    assert _posting(engine, company_id, "JR99") is None


def _outcome(pid: str, disposition: str, t0: datetime) -> Any:
    from boardwatch.core.models import PendingDetailOutcome

    return PendingDetailOutcome(
        provider_posting_id=pid, listing=_row(pid), kind="failed",
        first_seen_at=t0 - timedelta(days=2), last_seen_at=t0,
        failed_nights=1, last_tried_at=t0, last_status=200,
        disposition=disposition,  # type: ignore[arg-type]
    )


def test_a_non_workday_board_contributes_no_pending_counts(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T354e: a board whose provider never retries pending details contributes
    nothing — no outcomes, no retry GETs — while the run still reports a
    measured (all-zero) pending block with its open count from the table."""
    from boardwatch.providers.greenhouse import GreenhouseProvider

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    gh_url = GreenhouseProvider().board_url("acme")
    # Swap the company to Greenhouse so the scan runs a non-retrying provider.
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE companies SET provider='greenhouse', slug='acme' WHERE id=:cid"),
            {"cid": company_id},
        )
    host = _Host()
    host.rows = [_row("JR1")]
    with respx.mock(assert_all_called=False) as mock:
        mock.get(gh_url).mock(
            return_value=httpx.Response(200, json={"jobs": []})
        )
        summary = run_scan(engine, _settings(tmp_path), finish=False)
    assert summary.pending_healed == 0
    assert summary.pending_failed == 0
    assert summary.pending_deferred == 0
    assert summary.pending_gone == 0
    assert summary.pending_expired == 0
    assert summary.pending_dropped == 0
    assert summary.pending_retry_gets == 0
    # The Workday record is untouched by a Greenhouse board — still open.
    assert summary.pending_open == 1
    assert len(_pending(engine)) == 1


# --- T354e fix round 1 (Codex): the counts must be requests sent and writes
# --- committed, not attempts decided and outcomes produced. ----------------


def test_a_transport_retry_counts_both_requests_it_sent(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 1: JR99's retry answers 503 then 200, so the Fetcher SENT two GETs
    for one record. `pending_retry_gets` must count requests sent (2), not
    tries decided (1): requests_per_recovered is real requests per recovered
    JD (2 / 1 = 2.0). The fixture's own request log proves two sends."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR99")]
    base_handler = host.handler
    seen = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and str(request.url).endswith("Role_JR99"):
            seen["n"] += 1
            if seen["n"] == 1:
                host.requests.append((request.method, str(request.url)))
                return httpx.Response(503)
        return base_handler(request)

    host.requests.clear()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=flaky)
        # Default transport retries (3 attempts): the 503 is retried to a 200.
        summary = run_scan(engine, _settings(tmp_path, retries=3), finish=False)

    assert seen["n"] == 2  # the fixture Really sent two GETs for JR99
    assert len(host.detail_gets("JR99")) == 2
    assert summary.pending_healed == 1
    assert summary.pending_retry_gets == 2
    from boardwatch.reports.run_funnel import PendingDetailReport

    report = PendingDetailReport(
        healed=summary.pending_healed, failed=summary.pending_failed,
        deferred=summary.pending_deferred, gone=summary.pending_gone,
        expired=summary.pending_expired, dropped=summary.pending_dropped,
        retry_gets=summary.pending_retry_gets, open=summary.pending_open or 0,
    )
    assert report.requests_per_recovered == 2.0


def test_a_rolled_back_apply_counts_no_dispositions_but_still_counts_the_gets(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 2: a board whose apply raises (rolled back) keeps its pending
    records — the healed posting was never stored and the dropped record was
    never deleted. The funnel must count only RECONCILED dispositions: no
    healed, no dropped from that board. The retry GETs were sent, so they
    count. The table is the ground truth both ways."""
    from boardwatch.scan import coordinator as coordinator_module

    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    # JR80 heals (listed, 200); JR85 drops (unlisted on the clean sweep).
    _seed_pending(
        engine, company_id, "JR80", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_pending(
        engine, company_id, "JR85", first_seen=t0 - timedelta(days=2) + timedelta(minutes=1),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR1", t0)
    host = _Host()
    host.rows = [_row("JR1"), _row("JR80")]  # clean, short listing: JR85 unlisted

    real_apply = coordinator_module.apply_board

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated apply rollback (write-lock timeout)")

    monkeypatch.setattr(coordinator_module, "apply_board", boom)
    try:
        summary = _scan(engine, _settings(tmp_path), host)
    finally:
        monkeypatch.setattr(coordinator_module, "apply_board", real_apply)

    # The rollback is real: the board failed, an error was recorded, and the
    # table still holds BOTH records (nothing reconciled).
    assert summary.failed == 1
    assert any("apply failed" in e for e in summary.errors)
    assert sorted(r.provider_posting_id for r in _pending(engine)) == ["JR80", "JR85"]
    assert _posting(engine, company_id, "JR80") is None
    # Dispositions from a rolled-back apply: not counted.
    assert summary.pending_healed == 0
    assert summary.pending_dropped == 0
    assert summary.pending_failed == 0
    assert summary.pending_gone == 0
    assert summary.pending_expired == 0
    assert summary.pending_deferred == 0
    # ... but the retry GET was sent, so it counts.
    assert summary.pending_retry_gets == 1
    assert len(host.detail_gets("JR80")) == 1
    assert summary.pending_open == 2


def test_a_clean_full_sweep_counts_the_dropped_record(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 3 (test gap): JR99 is unlisted on a clean full sweep, so its record
    drops with no fetch. `pending_dropped` must be 1 — an always-zero counter
    would pass the all-zeros assertions elsewhere and fail here. The table
    agrees: the record is gone, and nothing was fetched for it."""
    company_id = _company(engine)
    t0 = datetime(2026, 12, 10, 10)
    clock = _Clock(t0)
    _pin_clock(monkeypatch, clock)
    _seed_pending(
        engine, company_id, "JR99", first_seen=t0 - timedelta(days=2),
        last_tried=t0 - timedelta(days=1),
    )
    _seed_open(engine, company_id, "JR5", t0)
    host = _Host()
    host.rows = [_row("JR5")]  # a complete, short listing that does not list JR99
    summary = _scan(engine, _settings(tmp_path), host)

    assert summary.pending_dropped == 1
    assert summary.pending_retry_gets == 0
    assert host.detail_gets("JR99") == []
    assert _pending(engine) == []
    assert summary.pending_open == 0
    kept = _posting(engine, company_id, "JR5")
    assert kept is not None and kept.status == "open"
