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
    gone handling apply to it, a heal deletes its record, and its sightings stay the
    record's originals (never the retry night)."""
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
    assert healed.last_seen_at == last_seen + timedelta(minutes=100)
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
    """Blocker 2, gone half: a listed pending row whose detail answers 404/410 drops
    its record — the ordinary loop used to record it `failed` and keep it, then the
    retry sweep skipped it as listed, so it lived forever."""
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
    assert _pending(engine) == []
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
