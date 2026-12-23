"""Storing and loading identities (design §1.2, §2.2, §6.3)."""

from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import event, insert, update

from boardwatch.core.posting_identity import compute_identities
from boardwatch.store.identity_queries import (
    identities_complete,
    load_identities,
    load_identity_inputs,
    write_identities,
)
from boardwatch.store.param_chunks import ID_CHUNK_SIZE
from boardwatch.store.tables import posting_identities, postings


def _retitle(engine, posting_id: int, title: str) -> None:
    """A title change with no body change — not a revision, but a new identity key."""
    with engine.begin() as conn:
        conn.execute(
            update(postings)
            .where(postings.c.id == posting_id)
            .values(title=title, normalized_title=title.casefold())
        )


def _clear_locations(engine, posting_id: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(postings).where(postings.c.id == posting_id).values(locations_json=None)
        )


def _stale_row(engine, posting_id: int) -> None:
    """An identity written at a previous algorithm version."""
    with engine.begin() as conn:
        conn.execute(
            insert(posting_identities).values(
                posting_id=posting_id,
                kind="exact_quad",
                identity_key="old" + "0" * 61,
                algorithm_version="p6.0-stale",
                created_at=datetime(2026, 1, 1),
            )
        )


def test_load_identities_distinguishes_all_from_none(seed_dedup):
    """`None` means every posting; `[]` means none. They must not collapse.

    The distinction exists because both `identities verify` and the funnel's `unique` sweep
    need "all" and cannot pass an id list: SQLite caps bound parameters at 32766 (measured on
    3.45.1 — 23,455 succeed, 32,767 raise) and the live corpus is already 23,455, so an IN
    list made the verification path itself the thing that fails as breadth grows. Collapsing
    `[]` into "all" would be worse than the cliff: the ranker passes the eligible ids, so an
    empty shortlist would silently dedup against the whole corpus.
    """
    seed = seed_dedup(count=2)
    with seed.engine.begin() as conn:
        for row in load_identity_inputs(conn):
            write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
    with seed.engine.connect() as conn:
        every = load_identities(conn)
        named = load_identities(conn, [seed.posting_ids[0]])
        assert load_identities(conn, []) == {}
    assert set(every) == set(seed.posting_ids)
    assert set(named) == {seed.posting_ids[0]}


def test_non_string_location_elements_are_not_location_evidence(seed_dedup):
    """JSON `[null]` must not become the location component `["none"]`.

    The loader used `str(x)`, which turned an explicit absence into a truthy string, so two
    postings whose provider emitted `[null]` could suppress each other on "evidence" neither
    one has — contradicting D-083, which says a posting with no location evidence emits no
    location-bearing identity at all.
    """
    seed = seed_dedup(count=1)
    with seed.engine.begin() as conn:
        conn.execute(
            update(postings)
            .where(postings.c.id == seed.posting_ids[0])
            .values(locations_json=[None])
        )
    with seed.engine.connect() as conn:
        row = next(r for r in load_identity_inputs(conn) if r.posting_id == seed.posting_ids[0])
    assert row.locations == []
    kinds = {i.kind for i in compute_identities(row)}
    assert "exact_quad" not in kinds
    assert kinds == {"exact_provider", "content_hash_only"}


def test_write_is_idempotent(seed_dedup):
    seed = seed_dedup()
    with seed.engine.begin() as conn:
        rows = load_identity_inputs(conn)
        identities = compute_identities(rows[0])
        first = write_identities(conn, seed.posting_ids[0], identities, now=seed.now)
        second = write_identities(conn, seed.posting_ids[0], identities, now=seed.now)
    assert first == len(identities)
    assert second == 0


def test_load_filters_to_the_current_algorithm_version(seed_dedup):
    """A version bump must degrade to 'no identities yet', never to a mixed comparison."""
    seed = seed_dedup()
    _stale_row(seed.engine, seed.posting_ids[0])
    with seed.engine.connect() as conn:
        assert load_identities(conn, [seed.posting_ids[0]]) == {}


def test_loaded_inputs_carry_everything_the_resolver_needs(seed_dedup):
    seed = seed_dedup()
    with seed.engine.connect() as conn:
        (row,) = load_identity_inputs(conn)
    assert row.posting_id == seed.posting_ids[0]
    assert row.company_name  # joined from companies, not left as an id
    assert row.first_seen_at is not None


def test_a_posting_with_locations_round_trips_to_an_exact_quad(seed_dedup):
    """The loader must hand `compute_identities` something it can actually use.

    `postings.locations_json` is a JSON column, so a SELECT returns a list. A loader that
    stringifies it does not raise — the identity function simply finds no usable locations,
    returns None, and drops all three location-bearing kinds. Dedup then suppresses nothing,
    forever, with every hand-built unit test still green. Only a real write followed by a
    real read can see this, which is why it lives here and not beside compute_identities.

    `seed_dedup` writes `locations_json=["Remote"]`, so the precondition holds.
    """
    seed = seed_dedup()
    with seed.engine.connect() as conn:
        (row,) = load_identity_inputs(conn)
    assert isinstance(row.locations, list) and row.locations
    assert "exact_quad" in {i.kind for i in compute_identities(row)}


def test_an_explicit_id_list_bounds_the_load(seed_dedup):
    """`None` means all; `[]` means none. An empty list must not silently mean 'everything'."""
    seed = seed_dedup()
    with seed.engine.connect() as conn:
        assert len(load_identity_inputs(conn)) >= 1
        assert load_identity_inputs(conn, []) == ()
        assert [r.posting_id for r in load_identity_inputs(conn, [seed.posting_ids[0]])] == [
            seed.posting_ids[0]
        ]


def test_an_explicit_id_list_is_read_by_primary_key_not_by_walking_the_open_set(seed_dedup):
    """Each id chunk seeks `postings` by primary key, and a closed id is still left out.

    A bare `status = 'open'` beside `id IN (...)` lets SQLite (no ANALYZE statistics, as on the
    live store) seek `ix_postings_corpus` and walk every open posting once per 500-id chunk: the
    funnel's dedup read of 63,507 ids cost 16.5 s that way on 2026-11-29. The fixture's plan is
    the production plan because neither store has statistics.
    """
    seed = seed_dedup(count=2)
    with seed.engine.begin() as conn:
        conn.execute(
            update(postings).where(postings.c.id == seed.posting_ids[1]).values(status="closed")
        )
    seen: list[tuple[str, Any]] = []

    @event.listens_for(seed.engine, "before_cursor_execute")
    def _grab(conn: Any, cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "FROM postings" in statement:
            seen.append((statement, parameters))

    # A full production-sized chunk: with two ids the planner happens to pick the primary key
    # even for the bare status term, so a short list would pass against the walk.
    absent = range(10_000, 10_000 + ID_CHUNK_SIZE - len(seed.posting_ids))
    with seed.engine.connect() as conn:
        rows = load_identity_inputs(conn, [*seed.posting_ids, *absent])
    event.remove(seed.engine, "before_cursor_execute", _grab)
    assert [r.posting_id for r in rows] == [seed.posting_ids[0]]
    assert seen
    with seed.engine.connect() as conn:
        for statement, parameters in seen:
            plan = " ".join(
                str(row[3])
                for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            )
            assert "SEARCH postings USING INTEGER PRIMARY KEY" in plan, plan
            assert "ix_postings_corpus" not in plan, plan


def test_round_trip_through_the_store_matches_direct_computation(seed_dedup):
    seed = seed_dedup()
    with seed.engine.begin() as conn:
        (row,) = load_identity_inputs(conn)
        write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
    with seed.engine.connect() as conn:
        stored = load_identities(conn, [seed.posting_ids[0]])[seed.posting_ids[0]]
    assert set(stored) == set(compute_identities(row))


def test_a_retitle_rewrites_the_row_instead_of_leaving_it_stale(seed_dedup):
    """A title change with an unchanged body is not a revision, but it IS a new key.

    scan/apply.py refreshes title on every observation and gates revision on content_hash,
    so this is the ordinary case, not a corner. Insert-if-absent would leave the old key
    stored forever. See the task preamble and design §2.3.
    """
    seed = seed_dedup()
    with seed.engine.begin() as conn:
        (row,) = load_identity_inputs(conn)
        write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
    _retitle(seed.engine, seed.posting_ids[0], "Staff Platform Engineer")
    with seed.engine.begin() as conn:
        (revised,) = load_identity_inputs(conn)
        rewritten = write_identities(
            conn, revised.posting_id, compute_identities(revised), now=seed.now
        )
    with seed.engine.connect() as conn:
        stored = load_identities(conn, [seed.posting_ids[0]])[seed.posting_ids[0]]
    assert rewritten > 0
    assert set(stored) == set(compute_identities(revised))
    # The point: the superseded key is gone, not sitting beside the new one.
    assert len(stored) == len(compute_identities(revised))


def test_a_kind_that_stops_being_produced_is_deleted_not_orphaned(seed_dedup):
    """Losing location evidence drops three kinds (§2.1). They must not linger.

    An orphaned row would make `identities verify` red forever and would leave a
    suppressing `exact_quad` key in the table for a posting that no longer earns one.
    """
    seed = seed_dedup()
    with seed.engine.begin() as conn:
        (row,) = load_identity_inputs(conn)
        write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
    _clear_locations(seed.engine, seed.posting_ids[0])
    with seed.engine.begin() as conn:
        (bare,) = load_identity_inputs(conn)
        write_identities(conn, bare.posting_id, compute_identities(bare), now=seed.now)
    with seed.engine.connect() as conn:
        stored = load_identities(conn, [seed.posting_ids[0]])[seed.posting_ids[0]]
    assert {i.kind for i in stored} == {"exact_provider", "content_hash_only"}


def test_completeness_is_false_while_any_open_posting_lacks_an_identity(seed_dedup):
    """Two postings, one backfilled. `if identities:` would say True here.

    That is the whole point of the gate: a partial backfill must report
    `not instrumented`, never a number measured over the subset that happens to
    be present (design §2.2).
    """
    seed = seed_dedup(count=2)
    with seed.engine.connect() as conn:
        assert identities_complete(conn) is False
    with seed.engine.begin() as conn:
        (first, *_) = load_identity_inputs(conn)
        write_identities(conn, first.posting_id, compute_identities(first), now=seed.now)
    with seed.engine.connect() as conn:
        assert identities_complete(conn) is False
    with seed.engine.begin() as conn:
        for row in load_identity_inputs(conn):
            write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
    with seed.engine.connect() as conn:
        assert identities_complete(conn) is True


def test_completeness_ignores_identities_at_another_version(seed_dedup):
    """A version bump must drop completeness to False, not carry the old rows forward."""
    seed = seed_dedup()
    _stale_row(seed.engine, seed.posting_ids[0])
    with seed.engine.connect() as conn:
        assert identities_complete(conn) is False


def test_a_rebuild_removes_the_cross_host_row_of_a_name_that_normalizes_to_nothing(seed_dedup):
    seed = seed_dedup(count=1)
    with seed.engine.begin() as conn:
        (row,) = load_identity_inputs(conn)
        write_identities(conn, row.posting_id, compute_identities(row), now=seed.now)
        assert "cross_host" in {i.kind for i in load_identities(conn)[row.posting_id]}
        unnamed = replace(row, company_name="\u682a\u5f0f\u4f1a\u793e")
        write_identities(conn, row.posting_id, compute_identities(unnamed), now=seed.now)
        assert "cross_host" not in {i.kind for i in load_identities(conn)[row.posting_id]}
        assert identities_complete(conn)
