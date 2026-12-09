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
from sqlalchemy import Connection, Engine, insert, select, text, update

from boardwatch.core.normalize import normalize_title
from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext, detail_payload, queue_payload
from boardwatch.providers.registry import PROVIDER_CLASSES
from boardwatch.reports.outcomes import DIMENSIONS, NONE, Record
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.events import append_event
from boardwatch.store.freshness_queries import LISTED_WITHOUT_REFRESH
from boardwatch.store.tables import postings, runs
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
    fails here."""
    lagging = {
        cls.name for cls in PROVIDER_CLASSES
        if "listed_ids=" in inspect.getsource(inspect.getmodule(cls))  # type: ignore[arg-type]
    }
    assert lagging == LISTED_WITHOUT_REFRESH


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
