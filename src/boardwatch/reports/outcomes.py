"""Whether boardwatch's ranking predicts employer responses (T398, D-743).

A pure report over the applications the person recorded. `stats outcomes` and `GET /api/outcomes`
both call `outcomes_report`, so the CLI and the page cannot disagree. Nothing here feeds ranking,
the final gate or the value model (T366): using outcomes as a label is a separate, future
decision.

**Population.** Applications whose current status is in `APPLIED_STATUSES`, each segmented by the
`sent` snapshot taken when it was marked applied (T385). One without a snapshot (an import, a mark
before T385) is in the `unknown` segment of every snapshot dimension: counted, never dropped.

**Tiers** are folded from the events of the application's current cycle, not its current status,
so a rejection after an interview still reached the interview tier. A cycle starts at the latest
move into the applied set (its creation as applied, or a re-apply after a withdrawal): a
re-application does not inherit the answers of the attempt it replaced, and its segments read
the `sent` snapshot taken in that cycle. When the cycle starts with an answer (an import or
`track add --status rejected`), or with an import that gave no date (its created event carries the
import time, as `lead_aging_queries` reads it), the tiers count but the timing is unknown: it is
left out of the median and counted apart.

- responded: any move to `interviewing`, `offer` or `rejected`;
- interviewed: `interviewing` or `offer`, ever;
- offer: `offer`, ever;
- no response: never responded, and submitted `NO_RESPONSE_AFTER_DAYS` or more days ago;
- in flight: never responded, and younger than that. In flight is left out of every rate (it is
  neither a yes nor a no yet) and reported on its own.

**Honesty rules** (career-ops `calibrate.mjs` in substance), each pinned by a test:

- no rate on fewer than `RATE_FLOOR` resolved applications: k of n only;
- every rate carries a Wilson 95% interval;
- the median days to an answer names how many are still waiting (right-censored, left out);
- a same-day catch-up entry (an answer dated on the submission day but recorded more than
  `CATCH_UP_DAYS` later) is left out of the median and counted;
- no comparison unless both sides have `COMPARE_FLOOR` resolved applications and their intervals
  do not overlap; otherwise "not distinguishable at this n".
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, exists, func, select

from boardwatch.core.clock import to_naive_utc
from boardwatch.store.applications import APPLIED_STATUSES
from boardwatch.store.freshness_queries import PUBLISHED_DATE_PROVIDERS, restamped_days
from boardwatch.store.lead_aging_queries import IMPORT_SOURCE
from boardwatch.store.tables import application_events, applications

#: Days without an answer after which an application counts as "no response". The Applied page's
#: `QUIET_AFTER_DAYS` (delivery/api.py), held equal by a test rather than imported, so this
#: report does not load the web payload module.
NO_RESPONSE_AFTER_DAYS = 21
RATE_FLOOR = 10
COMPARE_FLOOR = 20
CATCH_UP_DAYS = 7
#: The two-sided 95% normal quantile.
Z95 = 1.959963984540054

RESPONSE_STATUSES = frozenset({"interviewing", "offer", "rejected"})
INTERVIEW_STATUSES = frozenset({"interviewing", "offer"})

#: The ranker's score is a weighted mean of components on 0-1, so it is on 0-1 too: five bands of
#: 0.2. The last is closed at 1.0.
SCORE_BANDS: tuple[tuple[float, float, str], ...] = (
    (0.0, 0.2, "0.0-0.2"), (0.2, 0.4, "0.2-0.4"), (0.4, 0.6, "0.4-0.6"),
    (0.6, 0.8, "0.6-0.8"), (0.8, 1.0, "0.8-1.0"),
)
COVERAGE_BANDS: tuple[tuple[float, float, str], ...] = (
    (0.0, 0.25, "0-25%"), (0.25, 0.5, "25-50%"), (0.5, 0.75, "50-75%"), (0.75, 1.0, "75-100%"),
)
#: Days from boardwatch first seeing the posting to the application.
LEAD_TIME_BANDS: tuple[tuple[int, int, str], ...] = (
    (0, 2, "0-2 days"), (3, 7, "3-7 days"), (8, 30, "8-30 days"), (31, 10**9, "over 30 days"),
)
UNKNOWN = "unknown"
NONE = "none"


@dataclass(frozen=True)
class Event:
    to_status: str | None
    occurred_at: datetime
    recorded_at: datetime
    event_type: str = "status_change"
    from_status: str | None = None
    sent: Mapping[str, Any] | None = None
    #: `application_events.source`: who wrote the event (`user`, `web`, `import`, ...).
    source: str | None = None
    #: The event is an Undo of the change before it (`detail_json.revert`, group D follow-up 12).
    revert: bool = False


@dataclass(frozen=True)
class Record:
    """One application as the report reads it: its CURRENT cycle's events (see `cycle`) and the
    `sent` snapshot taken in that cycle, or None. Timestamps are naive UTC."""

    application_id: int
    status: str
    submitted_at: datetime | None
    events: tuple[Event, ...]
    sent: Mapping[str, Any] | None
    #: The cycle starts with an import that gave no date: its start is the import time.
    undated_import: bool = False


@dataclass(frozen=True)
class Fold:
    """One application's tiers, from its current cycle."""

    record: Record
    responded: bool
    interviewed: bool
    offer: bool
    resolved: bool
    days_to_answer: float | None
    catch_up: bool
    #: The cycle began with an answer, so when it was sent is not recorded.
    timing_unknown: bool = False


# --------------------------------------------------------------------------------- the reading


def _corrects(e: Event) -> bool:
    """Whether `e` cancels the change before it rather than recording something that happened:
    an Undo (`revert`), or a move from an answer back to `applied`, which no employer makes, so
    it can only correct a mis-recorded answer (group D follow-ups 3 and 12)."""
    return e.event_type == "status_change" and (
        e.revert or (e.to_status == "applied" and e.from_status in RESPONSE_STATUSES)
    )


def cycle(events: Sequence[Event]) -> tuple[Event, ...]:
    """The events from the latest move into the applied set onward, in ledger order: the
    creation as an applied status, or a move into one from outside it (a re-apply after a
    withdrawal). With no such move, every event.

    A correction (`_corrects`) is not an event of the cycle: it removes the change it undoes (the
    latest kept status event, notes skipped, when that is the status it moves away from) and
    never starts a cycle, so
    an Undo after a withdrawal keeps the cycle and its submission, and an Undo after a mis-clicked
    rejection leaves no answer behind. When the change it undoes is the cycle's own entry — an
    application that entered as an answer and was corrected to `applied` — the entry is rewritten
    as `applied` at its own date, so it reads exactly as an application that entered as `applied`
    from that date."""
    kept: list[Event] = []
    for e in events:
        if _corrects(e):
            # The latest status event kept, skipping notes.
            moves = [i for i, k in enumerate(kept) if k.event_type != "note"]
            if moves and kept[moves[-1]].to_status == e.from_status:
                if len(moves) > 1:
                    del kept[moves[-1]]
                elif e.to_status == "applied" and kept[moves[-1]].to_status in RESPONSE_STATUSES:
                    kept[moves[-1]] = replace(kept[moves[-1]], to_status="applied",
                                               from_status=None)
            continue
        entered = e.to_status in APPLIED_STATUSES and (
            e.event_type == "created" or e.from_status not in APPLIED_STATUSES
        )
        if entered:
            kept = []
        kept.append(e)
    return tuple(kept)


def load_records(conn: Connection) -> list[Record]:
    """Every application in `APPLIED_STATUSES` with its current cycle's events and that cycle's
    newest `sent` snapshot."""
    apps = conn.execute(
        select(applications.c.id, applications.c.status, applications.c.submitted_at,
               applications.c.created_at)
        .where(applications.c.status.in_(APPLIED_STATUSES))
        .order_by(applications.c.id)
    ).all()
    ids = [a.id for a in apps]
    events: dict[int, list[Event]] = {i: [] for i in ids}
    undated: set[int] = set()
    if ids:
        for row in conn.execute(
            select(application_events.c.application_id, application_events.c.event_type,
                   application_events.c.from_status, application_events.c.to_status,
                   application_events.c.occurred_at, application_events.c.recorded_at,
                   application_events.c.detail_json, application_events.c.source)
            .where(application_events.c.application_id.in_(ids))
            .order_by(application_events.c.id)
        ):
            detail = row.detail_json if isinstance(row.detail_json, dict) else {}
            sent = detail.get("sent")
            events[row.application_id].append(Event(
                row.to_status, to_naive_utc(row.occurred_at), to_naive_utc(row.recorded_at),
                event_type=str(row.event_type), from_status=row.from_status,
                sent=sent if isinstance(sent, dict) else None, source=row.source,
                revert=detail.get("revert") is True,
            ))
            if row.event_type == "created" and row.source == IMPORT_SOURCE:
                undated.add(row.application_id)
    records = []
    for a in apps:
        current = cycle(events[a.id])
        entry = current[0] if current else None
        undated_import = (
            a.id in undated and entry is not None and entry.event_type == "created"
            and entry.occurred_at == to_naive_utc(a.created_at)
        )
        snapshot = next((e.sent for e in reversed(current) if e.sent is not None), None)
        records.append(Record(
            application_id=a.id, status=str(a.status),
            submitted_at=None if a.submitted_at is None else to_naive_utc(a.submitted_at),
            events=current, sent=snapshot, undated_import=undated_import,
        ))
    return records


def count_withdrawn(conn: Connection) -> int:
    """Applications now `withdrawn` after they were sent: outside the population, and said so
    rather than dropped. A withdrawal before applying (no `submitted_at`, which is set on entering
    `applied` and kept on withdrawal) was never in it, and a job is counted once, at its latest
    sent attempt (group D follow-up 16)."""
    later = applications.alias("later")
    return int(conn.execute(
        select(func.count()).select_from(applications).where(
            applications.c.status == "withdrawn",
            applications.c.submitted_at.is_not(None),
            ~exists().where(
                later.c.job_id == applications.c.job_id,
                later.c.attempt_no > applications.c.attempt_no,
                later.c.submitted_at.is_not(None),
            ),
        )
    ).scalar_one())


def _local_day(moment: datetime) -> Any:
    return moment.replace(tzinfo=UTC).astimezone().date()


def fold(record: Record, now: datetime) -> Fold:
    """The tiers of one application's current cycle as of `now` (naive UTC)."""
    events = record.events
    responses = sorted(
        (e for e in events if e.to_status in RESPONSE_STATUSES), key=lambda e: e.occurred_at
    )
    reached = {e.to_status for e in events}
    entry = events[0] if events else None
    # The cycle's own entry is the submission when it entered as `applied`. One that entered as
    # an answer (an import, `track add --status rejected`) or as an undated import has no
    # submission time of its own.
    timing_unknown = entry is None or entry.to_status != "applied" or record.undated_import
    start = entry.occurred_at if entry is not None else (record.submitted_at or now)
    responded = bool(responses)
    days: float | None = None
    catch_up = False
    if responses and not timing_unknown:
        first = responses[0]
        days = max(0.0, (first.occurred_at - start).total_seconds() / 86_400)
        catch_up = (
            _local_day(first.occurred_at) == _local_day(start)
            and first.recorded_at - first.occurred_at > timedelta(days=CATCH_UP_DAYS)
        )
    return Fold(
        record=record,
        responded=responded,
        interviewed=bool(reached & INTERVIEW_STATUSES),
        offer="offer" in reached,
        resolved=responded or now - start >= timedelta(days=NO_RESPONSE_AFTER_DAYS),
        days_to_answer=days,
        catch_up=catch_up,
        timing_unknown=responded and timing_unknown,
    )


# ------------------------------------------------------------------------------- the numbers


def wilson(k: int, n: int) -> tuple[float, float]:
    """The Wilson score interval at 95% for k successes in n trials."""
    if n <= 0:
        raise ValueError("an interval needs at least one trial")
    p = k / n
    z2 = Z95 * Z95
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = (Z95 / (1 + z2 / n)) * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return max(0.0, centre - half), min(1.0, centre + half)


def rate(k: int, n: int) -> dict[str, Any]:
    """k of n, with the rate and its interval only from `RATE_FLOOR` resolved applications."""
    if n < RATE_FLOOR:
        return {"k": k, "n": n, "rate": None, "ci": None}
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n, "ci": [lo, hi]}


def compare(a: Mapping[str, Any], b: Mapping[str, Any]) -> str:
    """"higher", "lower", or "not distinguishable at this n", for rate `a` against rate `b`."""
    if a["n"] < COMPARE_FLOOR or b["n"] < COMPARE_FLOOR or a["ci"] is None or b["ci"] is None:
        return "not distinguishable at this n"
    if a["ci"][0] > b["ci"][1]:
        return "higher"
    if a["ci"][1] < b["ci"][0]:
        return "lower"
    return "not distinguishable at this n"


def _band(value: Any, bands: Sequence[tuple[float, float, str]], *, closed_top: bool) -> str:
    if not isinstance(value, int | float) or isinstance(value, bool) or math.isnan(value):
        return NONE
    for i, (lo, hi, label) in enumerate(bands):
        last = i == len(bands) - 1
        if lo <= value < hi or (last and closed_top and value == hi):
            return label
    return NONE


def _lead_time(sent: Mapping[str, Any], record: Record) -> str:
    seen = sent.get("first_seen")
    if not isinstance(seen, str) or record.submitted_at is None:
        return NONE
    try:
        first = to_naive_utc(datetime.fromisoformat(seen))
    except ValueError:
        return NONE
    days = (record.submitted_at - first).days
    for lo, hi, label in LEAD_TIME_BANDS:
        if lo <= days <= hi:
            return label
    return NONE


def _date_reset(sent: Mapping[str, Any], _record: Record) -> str:
    """Whether the employer's date had been reset when the application was sent (T402): `reset`
    or `not reset`, from the snapshot's provider and dates. `none` when the provider's date is not
    a publish date or a date is missing, because then there is nothing to read."""
    provider, posted, seen = sent.get("provider"), sent.get("posted_at"), sent.get("first_seen")
    if provider not in PUBLISHED_DATE_PROVIDERS:
        return NONE
    if not isinstance(provider, str) or not isinstance(posted, str) or not isinstance(seen, str):
        return NONE
    try:
        posted_at, first_seen = datetime.fromisoformat(posted), datetime.fromisoformat(seen)
    except ValueError:
        return NONE
    return "not reset" if restamped_days(provider, posted_at, first_seen) is None else "reset"


def _text(sent: Mapping[str, Any], key: str) -> str:
    value = sent.get(key)
    return value if isinstance(value, str) and value else NONE


#: Each segment dimension: its name and how it reads a record. A record without a snapshot is
#: `unknown` on every one of them.
DIMENSIONS: tuple[tuple[str, Callable[[Mapping[str, Any], Record], str]], ...] = (
    ("score band", lambda s, _r: _band(s.get("score"), SCORE_BANDS, closed_top=True)),
    ("lane", lambda s, _r: _text(s, "lane")),
    ("provider", lambda s, _r: _text(s, "provider")),
    ("persona", lambda s, _r: _text(s, "persona")),
    ("coverage band",
     lambda s, _r: _band(s.get("coverage_fraction"), COVERAGE_BANDS, closed_top=True)),
    ("first seen to applied", _lead_time),
    ("judge verdict", lambda s, _r: _text(s, "judge_verdict")),
    ("employer date reset", _date_reset),
)


def _segment_rows(folds: Sequence[Fold], key: Callable[[Fold], str]) -> list[dict[str, Any]]:
    groups: dict[str, list[Fold]] = {}
    for f in folds:
        groups.setdefault(key(f), []).append(f)
    rows = []
    for name in sorted(groups):
        group = groups[name]
        resolved = [f for f in group if f.resolved]
        n = len(resolved)
        rows.append({
            "segment": name,
            "applications": len(group),
            "in_flight": len(group) - n,
            "resolved": n,
            "responded": rate(sum(f.responded for f in resolved), n),
            "interviewed": rate(sum(f.interviewed for f in resolved), n),
            "offer": rate(sum(f.offer for f in resolved), n),
        })
    return rows


def _key(name: str) -> Callable[[Fold], str]:
    reader = dict(DIMENSIONS)[name]
    return lambda f: UNKNOWN if f.record.sent is None else reader(f.record.sent, f.record)


def _median(folds: Sequence[Fold]) -> dict[str, Any]:
    answered = [f for f in folds if f.responded and not f.catch_up and not f.timing_unknown]
    days = [f.days_to_answer for f in answered if f.days_to_answer is not None]
    return {
        "median_days": statistics.median(days) if days else None,
        "n": len(days),
        "still_waiting": sum(not f.responded for f in folds),
        "catch_up_excluded": sum(f.responded and f.catch_up for f in folds),
        "timing_unknown": sum(f.timing_unknown for f in folds),
    }


def _headline(score_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    order = [label for _lo, _hi, label in SCORE_BANDS]
    held = sorted(
        (r for r in score_rows if r["segment"] in order and r["resolved"] > 0),
        key=lambda r: order.index(r["segment"]),
    )
    if len(held) < 2:
        return {"top": None, "bottom": None, "verdict": "fewer than two score bands have "
                "resolved applications", "text": "Not enough resolved applications in two "
                "score bands to compare."}
    top, bottom = held[-1], held[0]
    verdict = compare(top["responded"], bottom["responded"])

    def said(row: Mapping[str, Any]) -> str:
        r = row["responded"]
        waiting = f", {row['in_flight']} in flight"
        if r["rate"] is None:
            return f"{r['k']} of {r['n']} (too few for a rate{waiting})"
        lo, hi = r["ci"]
        # One decimal: two intervals that do not overlap must not print as touching.
        return f"{r['rate']:.1%} [{lo:.1%}-{hi:.1%}] of {r['n']}{waiting}"

    text = (
        f"Top score band ({top['segment']}) vs bottom ({bottom['segment']}), among resolved "
        f"applications: responded {said(top)} vs {said(bottom)}"
    )
    text += (
        "; not distinguishable at this n." if verdict == "not distinguishable at this n"
        else f"; the top band responded {verdict}."
    )
    return {"top": top["segment"], "bottom": bottom["segment"], "verdict": verdict, "text": text}


def outcomes_report(
    records: Iterable[Record], now: datetime, *, withdrawn: int = 0
) -> dict[str, Any]:
    """The whole report as a JSON-ready dict. `now` is naive UTC. `withdrawn` counts the
    applications outside the population because they were withdrawn."""
    folds = [fold(r, now) for r in records]
    resolved = [f for f in folds if f.resolved]
    segments = {name: _segment_rows(folds, _key(name)) for name, _reader in DIMENSIONS}
    return {
        "applications": len(folds),
        "in_flight": len(folds) - len(resolved),
        "resolved": len(resolved),
        "no_snapshot": sum(f.record.sent is None for f in folds),
        "withdrawn_left_out": withdrawn,
        "overall": {
            "responded": rate(sum(f.responded for f in resolved), len(resolved)),
            "interviewed": rate(sum(f.interviewed for f in resolved), len(resolved)),
            "offer": rate(sum(f.offer for f in resolved), len(resolved)),
        },
        "days_to_answer": _median(folds),
        "segments": segments,
        "headline": _headline(segments["score band"]),
        "rules": {
            "no_response_after_days": NO_RESPONSE_AFTER_DAYS, "rate_floor": RATE_FLOOR,
            "compare_floor": COMPARE_FLOOR, "catch_up_days": CATCH_UP_DAYS,
            "score_bands": [label for _lo, _hi, label in SCORE_BANDS],
        },
    }
