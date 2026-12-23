"""D-802: `store/lane_twins.title_words` and `text_copies`, a lane copy joined to a posting by its
own text whatever employer name each carries. Every name is made up.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.engine import Engine

from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.lane_twins import text_copies, title_words
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import companies, jobs

NOW = datetime(2026, 11, 10, 12, 0, 0)


def _words(n: int, prefix: str = "w") -> str:
    """`n` distinct words, so `n - 4` distinct five-word runs."""
    return " ".join(f"{prefix}{i}" for i in range(n))


# 100 five-word runs. Its first 94 words share 90 of them (90%), its first 93 share 89 (89%).
BODY = _words(104)


def test_a_title_written_in_another_order_is_one_title() -> None:
    assert title_words("New Grad 2027: Software Engineer, Full Stack") == title_words(
        "Software Engineer, Full Stack - New College Grad 2027"
    )


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Software Engineer I", "Software Engineer II"),
        ("Software Engineer, Payments", "Software Engineer, Risk"),
    ],
)
def test_a_level_or_a_team_makes_another_title(a: str, b: str) -> None:
    assert title_words(a) != title_words(b)


def test_a_title_of_audience_words_only_says_nothing() -> None:
    assert title_words("New College Graduate 2027 - Early Career (Remote)") == frozenset()


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


def _add(
    engine: Engine,
    name: str,
    *,
    body: str = BODY,
    title: str = "Software Engineer",
    locations: list[str] | None = None,
) -> int:
    with engine.begin() as conn:
        company = int(conn.execute(insert(companies).values(
            name=name, provider="linkedin", slug=name.lower().replace(" ", "-"),
            source="user", watched=False,
        )).inserted_primary_key[0])
        job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
        return int(insert_posting(conn,
            company_id=company, job_id=job, provider_posting_id=name,
            title=title, normalized_title=title.lower(),
            url=f"https://jobs.example.com/{company}",
            locations_json=["Austin, TX"] if locations is None else locations,
            remote_policy="unknown", first_seen_at=NOW, last_seen_at=NOW, status="open",
            consecutive_missing=0, content_hash=f"hash-{name}", body_text=body,
        ))


def _copies(engine: Engine, lane: int, *holders: int) -> tuple[int, ...]:
    with engine.connect() as conn:
        return text_copies(conn, [lane], holders).get(lane, ())


def test_the_employers_name_is_not_compared(engine: Engine) -> None:
    lane = _add(engine, "Harbor Mutual | HM")
    holder = _add(engine, "Quill Insurance")
    assert _copies(engine, lane, holder) == (holder,)


@pytest.mark.parametrize(("kept_words", "copy"), [(94, True), (93, False)], ids=["90%", "89%"])
def test_ninety_percent_of_the_text_must_be_shared(
    engine: Engine, kept_words: int, copy: bool
) -> None:
    lane = _add(engine, "Acme")
    holder = _add(engine, "Bolt", body=_words(kept_words))
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


@pytest.mark.parametrize(("words", "copy"), [(64, True), (63, False)], ids=["60-runs", "59-runs"])
def test_a_short_text_is_no_evidence_even_when_identical(
    engine: Engine, words: int, copy: bool
) -> None:
    lane = _add(engine, "Acme", body=_words(words))
    holder = _add(engine, "Bolt", body=_words(words))
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


def test_an_empty_text_is_a_copy_of_nothing(engine: Engine) -> None:
    lane = _add(engine, "Acme", body="")
    holder = _add(engine, "Bolt", body="")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("lane_at", "holder_at"),
    [
        (["Austin, TX"], ["Austin, Texas, United States"]),
        (["Austin, TX"], []),
        ([], ["Austin, TX"]),
        (["Austin, TX"], ["United States"]),
        (["Remote"], ["Austin, TX"]),
        (["Denver, CO", "Austin, TX"], ["Austin, TX"]),
        (["Austin, TX"], ["US,TX,Austin"]),
    ],
)
def test_places_that_can_be_the_same(
    engine: Engine, lane_at: list[str], holder_at: list[str]
) -> None:
    lane = _add(engine, "Acme", locations=lane_at)
    holder = _add(engine, "Bolt", locations=holder_at)
    assert _copies(engine, lane, holder) == (holder,)


@pytest.mark.parametrize(
    ("lane_at", "holder_at"),
    [
        (["Austin, TX"], ["Denver, CO"]),
        (["Columbus, OH"], ["Columbus, GA"]),
        # A board's "country,state,city" spelling names a city too.
        (["Denver, CO"], ["US,TX,Austin"]),
    ],
)
def test_another_city_is_another_job(
    engine: Engine, lane_at: list[str], holder_at: list[str]
) -> None:
    lane = _add(engine, "Acme", locations=lane_at)
    holder = _add(engine, "Bolt", locations=holder_at)
    assert _copies(engine, lane, holder) == ()


def test_other_title_words_are_another_job(engine: Engine) -> None:
    lane = _add(engine, "Acme", title="Software Engineer, Payments")
    holder = _add(engine, "Bolt", title="Software Engineer, Risk")
    assert _copies(engine, lane, holder) == ()


@pytest.mark.parametrize(
    ("holder_says", "copy"),
    [
        ("Pay: $150,000 to $180,000.", True),
        ("Pay: $95,000 to $120,000.", False),
    ],
    ids=["same-pay", "disjoint-pay"],
)
def test_disjoint_pay_ranges_are_two_openings(
    engine: Engine, holder_says: str, copy: bool
) -> None:
    long = _words(400)
    lane = _add(engine, "Acme", body=f"{long} Pay: $150,000 to $180,000.")
    holder = _add(engine, "Bolt", body=f"{long} {holder_says}")
    assert _copies(engine, lane, holder) == ((holder,) if copy else ())


def test_the_closest_text_comes_first_then_the_lower_id(engine: Engine) -> None:
    lane = _add(engine, "Acme")
    near = _add(engine, "Bolt", body=_words(99))
    exact = _add(engine, "Cobalt")
    exact_later = _add(engine, "Dune")
    assert near < exact < exact_later
    assert _copies(engine, lane, exact_later, near, exact) == (exact, exact_later, near)


def test_a_posting_is_not_its_own_copy(engine: Engine) -> None:
    lane = _add(engine, "Acme")
    assert _copies(engine, lane, lane) == ()


@pytest.mark.parametrize(("lane_at", "holder_at"), [
    (["Kansas City, MO"], ["North Kansas City, MO"]),
    (["York, PA"], ["New York, NY"]),
    (["Palm Beach, FL"], ["Palm Beach Gardens, FL"]),
])
def test_a_city_inside_a_longer_name_is_another_city(
    lane_at: list[str], holder_at: list[str]
) -> None:
    from boardwatch.rank.same_place import may_be_same_place  # noqa: PLC0415

    assert not may_be_same_place(lane_at, holder_at)
    assert may_be_same_place(["New York, NY"], ["HQ - New York City"])

