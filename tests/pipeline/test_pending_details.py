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

from boardwatch.core.settings import Settings
from boardwatch.rank.listing_gate import LISTING_GATE_OFF_KEY
from boardwatch.scan.coordinator import run_scan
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

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, str(request.url)))
        if request.method == "GET":
            pid = str(request.url).rsplit("_", 1)[-1]
            status = self.detail_status.get(pid, 200)
            if status != 200:
                return httpx.Response(status)
            return httpx.Response(200, json=self.detail_payloads.get(pid, _detail(pid)))
        offset = int(__import__("json").loads(request.content)["offset"])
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
        import json

        return [
            int(json.loads(url))  # placeholder, replaced below
            for url in []
        ]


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
    tmp_path: Path, *, budget: int = 500, armed: tuple[str, ...] = ()
) -> Settings:
    return Settings(
        data_dir=tmp_path,
        config_dir=tmp_path,
        retry_attempts=1,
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
            ).inserted_primary_key[0]
        )


def _seed_open(engine: Engine, company_id: int, pid: str, now: datetime) -> None:
    with engine.begin() as conn:
        job_id = int(
            conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]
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
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=host.handler)
        return run_scan(engine, settings, finish=False)


def _two_nights_ago(day: datetime) -> datetime:
    return day - timedelta(days=2)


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
