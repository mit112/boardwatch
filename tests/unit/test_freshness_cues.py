"""T402: per-lead freshness cues — employer date reset, reopened, re-posted under a new id (D-745).

Each cue is a fact on the lead, read through the payload the page and MCP serve. Seeding is
`test_web_server`'s own `_deliver` (the lead, first seen at `NOW`) and `_undelivered` (an earlier
posting, then moved onto the lead's board). Stored titles go through `normalize_title`, as every
write path stores them.

The provider names below are literals from the decision (D-745), never read from
`PUBLISHED_DATE_PROVIDERS`: a test that read the constant would pass whatever the constant held.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, func, insert, select, text, update

from boardwatch.core.normalize import normalize_title
from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext, detail_payload, queue_payload
from boardwatch.providers.registry import PROVIDER_CLASSES
from boardwatch.reports.outcomes import DIMENSIONS, NONE, Record
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.events import append_event
from boardwatch.store.freshness_queries import LISTED_WITHOUT_REFRESH
from boardwatch.store.tables import board_scans, postings, runs
from tests.unit.test_web_server import NOW, _deliver, _undelivered


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    (tmp_path / "out").mkdir()
    (tmp_path / "queue").mkdir()
    return ApiContext(
        settings=load_settings(),
        out_root=(tmp_path / "out").resolve(),
        queue_root=(tmp_path / "queue").resolve(),
        owner_name="Example Owner",
        platform="darwin",
    )


def _set(conn: Connection, posting_id: int, **values: Any) -> None:
    conn.execute(update(postings).where(postings.c.id == posting_id).values(**values))


def _lead(conn: Connection, *, provider: str = "greenhouse", title: str = "Backend Engineer") -> int:
    lead, _ = _deliver(conn, "lead", provider=provider, title=title)
    _set(conn, lead, normalized_title=normalize_title(title))
    return lead


def _earlier(
    conn: Connection,
    lead: int,
    key: str,
    *,
    title: str = "Backend Engineer",
    first_seen_days: float,
    last_seen_days: float | None,
    closed_days: float | None = None,
    same_board: bool = True,
) -> int:
    """A posting first seen `first_seen_days` and last seen `last_seen_days` before the lead was
    first seen, and closed `closed_days` before it (default: a day after its last sighting).
    `last_seen_days=None` is a posting still open. On the lead's board unless `same_board` is False.
    """
    job = _undelivered(conn, key, title=title)
    posting = int(conn.execute(select(postings.c.id).where(postings.c.job_id == job)).scalar_one())
    values: dict[str, Any] = {
        "normalized_title": normalize_title(title),
        "first_seen_at": NOW - timedelta(days=first_seen_days),
    }
    if last_seen_days is None:
        values.update(status="open", closed_at=None, last_seen_at=NOW + timedelta(days=1))
    else:
        closed = last_seen_days - 1 if closed_days is None else closed_days
        values.update(
            status="closed",
            last_seen_at=NOW - timedelta(days=last_seen_days),
            closed_at=NOW - timedelta(days=closed),
        )
    if same_board:
        values["company_id"] = conn.execute(
            select(postings.c.company_id).where(postings.c.id == lead)
        ).scalar_one()
    _set(conn, posting, **values)
    return posting


def _fresh(engine: Engine, ctx: ApiContext, posting_id: int) -> dict[str, Any]:
    with engine.connect() as conn:
        payload = queue_payload(conn, ctx)
    served = [r for r in payload["rows"] + payload["review"] if r["posting_id"] == posting_id]
    assert len(served) == 1, "the lead must be served for its cues to mean anything"
    fresh: dict[str, Any] = served[0]["freshness"]
    return fresh


# ------------------------------------------------------------------------- employer date reset


@pytest.mark.parametrize(("provider", "expected"), [("ashby", 5), ("workday", None)])
def test_a_reset_date_is_flagged_on_a_publish_date_provider_and_not_on_an_edit_date_one(
    engine: Engine, ctx: ApiContext, provider: str, expected: int | None
) -> None:
    """Ashby's date is a publish date; Workday's moves with an edit (D-745). Same dates on both."""
    with engine.begin() as conn:
        lead = _lead(conn, provider=provider)
        _set(conn, lead, posted_at=NOW + timedelta(days=5, hours=2))
    assert _fresh(engine, ctx, lead)["employer_date_reset_days"] == expected


@pytest.mark.parametrize(
    ("after", "expected"),
    [(timedelta(days=1), None), (timedelta(days=1, hours=1), 1), (timedelta(days=-40), None)],
)
def test_the_reset_needs_more_than_one_day_after_the_first_sighting(
    engine: Engine, ctx: ApiContext, after: timedelta, expected: int | None
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn, provider="lever")
        _set(conn, lead, posted_at=NOW + after)
    assert _fresh(engine, ctx, lead)["employer_date_reset_days"] == expected


def test_no_date_is_no_reset(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn, provider="ashby")
        _set(conn, lead, posted_at=None)
    assert _fresh(engine, ctx, lead)["employer_date_reset_days"] is None


# ---------------------------------------------------------------------------------- reopened


def test_reopened_counts_only_the_postings_own_reopen_events(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        other = _earlier(conn, lead, "other", first_seen_days=50, last_seen_days=None)
        run = int(
            conn.execute(insert(runs).values(started_at=NOW, finished_at=NOW)).inserted_primary_key[0]
        )
        for kind in ("closed", "reopened", "closed", "reopened", "revised"):
            append_event(conn, lead, kind, run)  # type: ignore[arg-type]
        append_event(conn, other, "reopened", run)
    assert _fresh(engine, ctx, lead)["reopened"] == 2


def test_never_reopened_reads_zero(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
    assert _fresh(engine, ctx, lead)["reopened"] == 0


# ------------------------------------------------------------------------- re-posted, new id


def _reposted(engine: Engine, ctx: ApiContext, lead: int) -> datetime | None:
    value = _fresh(engine, ctx, lead)["reposted_after_close"]
    return None if value is None else datetime.fromisoformat(value).replace(tzinfo=None)


def _board_scan(
    conn: Connection,
    company_id: int,
    *,
    started_at: datetime,
    status: str = "complete",
    scan_kind: str = "board",
    board_enumerated: int | None = None,
) -> None:
    """One `board_scans` row for `company_id`. `conn` must be inside a transaction; the caller
    inserts the run row first when the fixture has not made one."""
    run_id = conn.execute(select(func.max(runs.c.id))).scalar()
    if run_id is None:
        run_id = conn.execute(
            insert(runs).values(started_at=NOW, finished_at=NOW)
        ).inserted_primary_key[0]
    conn.execute(
        insert(board_scans).values(
            run_id=int(run_id),
            company_id=company_id,
            started_at=started_at,
            finished_at=started_at,
            status=status,
            scan_kind=scan_kind,
            postings_listed=1,
            board_enumerated=board_enumerated,
        )
    )


def _company_of(conn: Connection, posting_id: int) -> int:
    return int(
        conn.execute(select(postings.c.company_id).where(postings.c.id == posting_id)).scalar_one()
    )


def _clear_board_scans(conn: Connection, company_id: int) -> None:
    """Remove every scan row for the board, so the only evidence is what a test seeds.
    `_deliver` writes one complete board scan at NOW to make the board enumerated; a repost
    test reasons about whole-board evidence and must name its own rows."""
    conn.execute(
        text("DELETE FROM board_scans WHERE company_id = :company"), {"company": company_id}
    )


def test_a_closed_posting_with_the_same_title_on_the_board_is_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        # keys in the store's own order (the board index sorts by posting id text), older first,
        # so a reader that kept the first match it met would name the older close
        _earlier(conn, lead, "a-older", first_seen_days=60, last_seen_days=41, closed_days=40)
        _earlier(conn, lead, "b-newer", first_seen_days=30, last_seen_days=11, closed_days=10)
    # the most recent close is the one named
    assert _reposted(engine, ctx, lead) == NOW - timedelta(days=10)


def test_an_instant_swap_is_a_repost_though_the_old_id_closes_after_the_new_one_appears(
    engine: Engine, ctx: ApiContext
) -> None:
    """The commonest repost: the old id is gone from the scan that first sees the new one, and the
    board closes it only after a second missed scan, a day after the new one appeared."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "swapped", first_seen_days=20, last_seen_days=1, closed_days=-1)
    assert _reposted(engine, ctx, lead) == NOW + timedelta(days=1)


def test_no_repost_cue_where_a_listed_posting_keeps_an_old_last_sighting(
    engine: Engine, ctx: ApiContext
) -> None:
    """The instant swap above, on Workday: its scan lists a known id without refreshing its
    `last_seen_at`, so that column cannot say the two were never listed together."""
    with engine.begin() as conn:
        lead = _lead(conn, provider="workday")
        _earlier(conn, lead, "swapped", first_seen_days=20, last_seen_days=1, closed_days=-1)
    assert _reposted(engine, ctx, lead) is None


def test_no_repost_cue_on_a_board_nothing_enumerates(engine: Engine, ctx: ApiContext) -> None:
    """A lane's find on an unwatched board: dropping out of a search is not the posting gone."""
    with engine.begin() as conn:
        lead, _ = _deliver(conn, "lead", watched=False)
        _set(conn, lead, normalized_title=normalize_title("Software Engineer"))
        _earlier(conn, lead, "swapped", title="Software Engineer",
                 first_seen_days=20, last_seen_days=1, closed_days=-1)
    with engine.connect() as conn:
        row = detail_payload(conn, ctx, lead)
    assert row is not None and row["row"]["status"] == "unverifiable"
    assert row["row"]["freshness"]["reposted_after_close"] is None


def test_the_lagging_providers_are_exactly_those_that_pass_listed_ids() -> None:
    """Derived from the sources, so a new provider that lists without refreshing joins the set or
    fails here. Ashby does so only on its hosted path, which the scan's own counts show."""
    lagging = {
        cls.name for cls in PROVIDER_CLASSES
        if "listed_ids=" in inspect.getsource(inspect.getmodule(cls))  # type: ignore[arg-type]
    }
    assert lagging == LISTED_WITHOUT_REFRESH | {"ashby"}


@pytest.mark.parametrize(("enumerated", "reposted"), [(None, True), (1, True), (2, False)])
def test_a_scan_that_skipped_a_listed_job_is_no_evidence_of_its_absence(
    engine: Engine, ctx: ApiContext, enumerated: int | None, reposted: bool
) -> None:
    """T455: a hosted Ashby scan lists a stored job without reading it, so its last sighting lags."""
    with engine.begin() as conn:
        lead = _lead(conn, provider="ashby")
        _earlier(conn, lead, "swapped", first_seen_days=30, last_seen_days=3)
        company = _company_of(conn, lead)
        _clear_board_scans(conn, company)
        first_seen = conn.execute(
            select(postings.c.first_seen_at).where(postings.c.id == lead)
        ).scalar_one()
        _board_scan(
            conn, company, started_at=first_seen - timedelta(days=1), board_enumerated=enumerated
        )
    assert (_reposted(engine, ctx, lead) is not None) is reposted


def test_siblings_first_seen_in_one_sweep_are_not_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    """A sibling first seen with the lead and closed since: listed together, two openings."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "sibling", first_seen_days=0, last_seen_days=-3)
    assert _reposted(engine, ctx, lead) is None


def test_a_posting_last_seen_in_the_sweep_that_first_saw_the_lead_is_not_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    """First seen a month before the lead and still listed in the scan that first saw it: the two
    were open at once, so they were two openings."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "overlap", first_seen_days=30, last_seen_days=0)
    assert _reposted(engine, ctx, lead) is None


def test_postings_first_seen_under_seven_days_apart_are_not_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    """Gone before the lead was first seen, but first seen only 6 days before it. This is the
    test the mutation "min span 0" fails."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "close-by", first_seen_days=6, last_seen_days=1)
    assert _reposted(engine, ctx, lead) is None


def test_seven_days_apart_is_a_repost(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "week", first_seen_days=7, last_seen_days=1, closed_days=0)
    assert _reposted(engine, ctx, lead) == NOW


def test_per_city_title_variants_are_not_a_repost(engine: Engine, ctx: ApiContext) -> None:
    """Three of four title words shared: a similarity match (Jaccard 0.6, the threshold
    career-ops dropped) would merge them. The mutation "fuzzy match" fails here."""
    with engine.begin() as conn:
        lead = _lead(conn, title="Senior Software Engineer, Denver")
        _earlier(conn, lead, "austin", title="Senior Software Engineer, Austin",
                 first_seen_days=60, last_seen_days=11)
    assert _reposted(engine, ctx, lead) is None


@pytest.mark.parametrize(
    ("last_seen_days", "expected"),
    [(90, NOW - timedelta(days=89)), (91, None)],
)
def test_the_last_sighting_must_be_within_ninety_days(
    engine: Engine, ctx: ApiContext, last_seen_days: int, expected: datetime | None
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "old", first_seen_days=200, last_seen_days=last_seen_days)
    assert _reposted(engine, ctx, lead) == expected


def test_an_open_posting_or_another_board_is_not_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "open", first_seen_days=60, last_seen_days=None)
        _earlier(conn, lead, "elsewhere", first_seen_days=60, last_seen_days=11, same_board=False)
    assert _reposted(engine, ctx, lead) is None


def test_offset_carrying_stamps_are_read_as_utc(engine: Engine, ctx: ApiContext) -> None:
    """The store holds naive-UTC and offset-carrying text side by side (three live `closed_at`
    values carry an offset). Each is compared as UTC, never raised on or read as local."""
    with engine.begin() as conn:
        lead = _lead(conn)
        earlier = _earlier(conn, lead, "offset", first_seen_days=30, last_seen_days=5)
        conn.execute(
            text("UPDATE postings SET last_seen_at = :last, closed_at = :closed WHERE id = :id"),
            {"last": "2026-08-20T07:00:00-05:00", "closed": "2026-08-21T07:00:00+05:00",
             "id": earlier},
        )
    assert _reposted(engine, ctx, lead) == datetime(2026, 8, 21, 2, 0)


def test_an_offset_last_sighting_equal_to_the_first_sighting_is_not_a_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    """Listed at the same instant is listed together. 07:00-05:00 IS the lead's first sighting
    (12:00 UTC); read as local it would be five hours before it, and a repost."""
    with engine.begin() as conn:
        lead = _lead(conn)
        earlier = _earlier(conn, lead, "boundary", first_seen_days=30, last_seen_days=5)
        conn.execute(
            text("UPDATE postings SET last_seen_at = :last WHERE id = :id"),
            {"last": "2026-08-26T07:00:00-05:00", "id": earlier},
        )
    assert _reposted(engine, ctx, lead) is None


def test_a_partial_board_scan_that_saved_the_new_posting_is_not_whole_board_evidence(
    engine: Engine, ctx: ApiContext
) -> None:
    """Path 1 (T402): the scan that first saw the new posting is `partial` — it saved the new
    posting but failed to parse the older one, so the older one's `last_seen_at` stays stale
    while both were listed. Without a complete whole-board scan in the window, no note."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "stale-partial", first_seen_days=30, last_seen_days=2, closed_days=1)
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        # An old complete scan, long before the window: it made the board enumerated (so the
        # lead is served and judged), but it predates the older posting's last sighting, so it
        # is not evidence either.
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=40))
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=1), status="partial")
    assert _reposted(engine, ctx, lead) is None


def test_a_failed_scan_followed_by_a_lane_first_sighting_is_not_whole_board_evidence(
    engine: Engine, ctx: ApiContext
) -> None:
    """Path 2 (T402): a `failed` board scan, then the new posting first seen by a lane
    (`scan_kind='lane'` row, or no board row at all). The older posting's `last_seen_at` is
    stale while both were listed, and no complete board scan saw the board without it."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "stale-lane", first_seen_days=30, last_seen_days=2, closed_days=1)
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=2), status="failed")
        _board_scan(conn, company_id, started_at=NOW, scan_kind="lane")
    assert _reposted(engine, ctx, lead) is None


def test_a_complete_board_scan_in_the_window_makes_the_repost(
    engine: Engine, ctx: ApiContext
) -> None:
    """A genuine instant swap: a `complete` `board` scan started after the older posting's
    last sighting and at or before the new posting's first sighting — the scan that saw the
    board without the older posting."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "swap-evidence", first_seen_days=30, last_seen_days=2, closed_days=1)
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=1))
    assert _reposted(engine, ctx, lead) == NOW - timedelta(days=1)


@pytest.mark.parametrize(
    ("offset_days", "expected"),
    [(2, None), (0, NOW - timedelta(days=1))],
)
def test_the_whole_board_evidence_window_is_strict_at_the_older_end_and_inclusive_at_the_lead_end(
    engine: Engine, ctx: ApiContext, offset_days: int, expected: datetime | None
) -> None:
    """Boundary: a complete board scan starting exactly at the older posting's `last_seen_at`
    (2 days before the lead's first sighting) is not after it — no note. One starting exactly
    at the lead's `first_seen_at` is in window — note."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "bounded", first_seen_days=30, last_seen_days=2, closed_days=1)
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=offset_days))
    assert _reposted(engine, ctx, lead) == expected


@pytest.mark.parametrize(
    ("status", "scan_kind"),
    [("complete", "lane"), ("unchanged", "board"), ("head", "board")],
)
def test_only_a_complete_board_scan_counts_as_evidence(
    engine: Engine, ctx: ApiContext, status: str, scan_kind: str
) -> None:
    """A `complete` scan of `scan_kind='lane'` does not count, and neither do the `unchanged`
    or `head` board statuses."""
    with engine.begin() as conn:
        lead = _lead(conn)
        _earlier(conn, lead, "no-evidence", first_seen_days=30, last_seen_days=2, closed_days=1)
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        # As in the partial-scan test: an old complete scan makes the board enumerated without
        # being evidence (it predates the older posting's last sighting).
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=40))
        _board_scan(
            conn, company_id, started_at=NOW - timedelta(days=1), status=status, scan_kind=scan_kind
        )
    assert _reposted(engine, ctx, lead) is None


def test_an_offset_carrying_scan_start_decides_as_utc(engine: Engine, ctx: ApiContext) -> None:
    """Offset-carrying scan starts are compared as UTC like every other stamp. 07:00-05:00 IS
    12:00 UTC — the lead's first sighting — and with the older posting last seen the day
    before, the inclusive end is met: a note. Read as local it would sit five hours before
    the first sighting and fail to qualify."""
    with engine.begin() as conn:
        lead = _lead(conn)
        earlier = _earlier(conn, lead, "offset-scan", first_seen_days=30, last_seen_days=2,
                           closed_days=1)
        assert earlier is not None
        company_id = _company_of(conn, lead)
        _clear_board_scans(conn, company_id)
        _board_scan(conn, company_id, started_at=NOW - timedelta(days=1))
        conn.execute(
            text("UPDATE board_scans SET started_at = :started WHERE company_id = :company"),
            {"started": "2026-08-26T07:00:00-05:00", "company": company_id},
        )
    assert _reposted(engine, ctx, lead) == NOW - timedelta(days=1)


def test_the_detail_carries_the_same_cues_as_the_row(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn, provider="workable")
        _set(conn, lead, posted_at=NOW + timedelta(days=3, hours=1))
        _earlier(conn, lead, "older", first_seen_days=30, last_seen_days=11)
    with engine.connect() as conn:
        detail = detail_payload(conn, ctx, lead)
    assert detail is not None
    assert detail["row"]["freshness"] == _fresh(engine, ctx, lead)
    assert detail["row"]["freshness"]["employer_date_reset_days"] == 3


# ------------------------------------------------------------------------ the outcome segment


def _segment(sent: dict[str, Any]) -> str:
    reader = dict(DIMENSIONS)["employer date reset"]
    record = Record(application_id=1, status="applied", submitted_at=NOW, events=(), sent=sent)
    return reader(sent, record)


@pytest.mark.parametrize(
    ("provider", "posted_at", "expected"),
    [
        ("ashby", "2026-08-30T12:00:00+00:00", "reset"),
        ("ashby", "2026-08-20T12:00:00+00:00", "not reset"),
        ("workday", "2026-08-30T12:00:00+00:00", NONE),
        ("ashby", None, NONE),
    ],
)
def test_the_outcome_segment_reads_the_snapshot_taken_when_applied(
    provider: str, posted_at: str | None, expected: str
) -> None:
    sent = {"provider": provider, "posted_at": posted_at, "first_seen": "2026-08-26T12:00:00+00:00"}
    assert _segment(sent) == expected
