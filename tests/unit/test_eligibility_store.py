from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, Table, insert, select

from boardwatch.core.clock import utcnow
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.eligibility import (
    DeterministicEvaluation,
    RequirementItem,
    SupportItem,
    get_evaluations,
    get_requirements,
    get_support,
    record_deterministic_evaluations,
    record_evaluation,
)
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import ensure_run
from boardwatch.store.tables import (
    companies,
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_requirements,
    eligibility_snapshots,
    eligibility_support,
    jobs,
    posting_versions,
)


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path)
    ensure_schema(eng)
    return eng


@pytest.fixture()
def version_id(engine: Engine) -> int:
    now = utcnow()
    with engine.begin() as conn:
        cid = int(conn.execute(insert(companies).values(
            name="Acme", provider="greenhouse", slug="acme", source="user", watched=True,
        )).inserted_primary_key[0])
        jid = int(conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0])
        pid = int(insert_posting(conn,
            company_id=cid, job_id=jid, provider_posting_id="p-1", title="Eng",
            normalized_title="eng", first_seen_at=now, last_seen_at=now, status="open",
            consecutive_missing=0, content_hash="h1", body_text="b",
        ))
        return int(conn.execute(insert(posting_versions).values(
            posting_id=pid, content_hash="h1", body_text="b", captured_at=now,
            run_id=None, capture_reason="new",
        )).inserted_primary_key[0])


def _requirements() -> list[RequirementItem]:
    return [
        RequirementItem(
            requiredness="required", requirement_text="5+ years Python",
            jd_locator={"span": [10, 25]}, disposition="met", rule_id="py_years",
            support=[
                SupportItem(profile_locator={"section": "experience", "idx": 0},
                            evidence_quote="8 years Python", support_kind="explicit"),
                SupportItem(profile_locator={"section": "skills"},
                            evidence_quote="Python (expert)", support_kind="corroborating"),
            ],
        ),
        RequirementItem(
            requiredness="required", requirement_text="US work authorization",
            jd_locator={"span": [40, 60]}, disposition="unknown",
        ),
    ]


def _kw(version_id: int, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        posting_version_id=version_id, profile_hash="pf1",
        profile_snapshot={"skills": ["python"]}, rules_hash="rl1",
        rules_snapshot={"min_years": 5}, input_fingerprint="fp-A",
        engine_kind="deterministic", engine_version="1", verdict="uncertain",
        score=0.5, requirements=_requirements(),
    )
    base.update(over)
    return base


def test_record_and_read_back_with_linked_evidence(engine, version_id):
    with engine.begin() as conn:
        eval_id = record_evaluation(conn, **_kw(version_id))
    with engine.connect() as conn:
        evals = get_evaluations(conn, version_id)
        reqs = get_requirements(conn, eval_id)
        support0 = get_support(conn, reqs[0].id)
    assert len(evals) == 1 and evals[0].verdict == "uncertain"
    assert [r.disposition for r in reqs] == ["met", "unknown"]
    assert reqs[0].jd_locator_json == {"span": [10, 25]}
    assert len(support0) == 2                     # N support items per requirement
    assert support0[0].evidence_quote == "8 years Python"


def test_deterministic_is_idempotent(engine, version_id):
    with engine.begin() as conn:
        first = record_evaluation(conn, **_kw(version_id))
    with engine.begin() as conn:
        second = record_evaluation(conn, **_kw(version_id))     # identical inputs
    assert first == second
    with engine.connect() as conn:
        assert len(get_evaluations(conn, version_id)) == 1      # no duplicate audit row


def test_llm_reruns_are_recorded_not_suppressed(engine, version_id):
    with engine.begin() as conn:
        a = record_evaluation(conn, **_kw(version_id, engine_kind="llm", provider="ollama",
                                          model="llama3", verdict="eligible"))
    with engine.begin() as conn:
        b = record_evaluation(conn, **_kw(version_id, engine_kind="llm", provider="ollama",
                                          model="llama3", verdict="ineligible"))
    assert a != b                                                # nondeterministic reruns kept
    with engine.connect() as conn:
        assert len(get_evaluations(conn, version_id)) == 2


def test_llm_reruns_with_the_same_idempotency_key_dedupe(engine, version_id):
    # A shared idempotency_key must resolve to one row idempotently, via insert-then-reselect,
    # so two concurrent writers meet the unique index as a no-op rather than an IntegrityError.
    shared = dict(engine_kind="llm", provider="ollama", model="llama3", idempotency_key="k-1")
    with engine.begin() as conn:
        first = record_evaluation(conn, **_kw(version_id, verdict="eligible", **shared))
    with engine.begin() as conn:
        second = record_evaluation(conn, **_kw(version_id, verdict="ineligible", **shared))
    assert first == second                                   # the key deduped to one row
    with engine.connect() as conn:
        assert len(get_evaluations(conn, version_id)) == 1   # no duplicate audit row


def test_evaluation_is_immutable(engine, version_id):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    with engine.begin() as conn:
        record_evaluation(conn, **_kw(version_id))
    with engine.begin() as conn, pytest.raises(IntegrityError):
        conn.execute(text("UPDATE eligibility_evaluations SET verdict='eligible' WHERE id=1"))


def _more_versions(engine: Engine, version_id: int, count: int) -> list[int]:
    """`version_id` and `count` further texts of the same posting."""
    with engine.begin() as conn:
        posting_id = conn.execute(
            select(posting_versions.c.posting_id).where(posting_versions.c.id == version_id)
        ).scalar_one()
        return [version_id] + [
            int(conn.execute(insert(posting_versions).values(
                posting_id=posting_id, content_hash=f"more-{i}", body_text="b", captured_at=utcnow(),
                run_id=None, capture_reason="revised",
            )).inserted_primary_key[0])
            for i in range(count)
        ]


def _batch(engine: Engine, items: list[DeterministicEvaluation], **over: Any) -> None:
    kw: dict[str, Any] = dict(
        profile_hash="pf1", profile_snapshot={"skills": ["python"]}, rules_hash="rl1",
        rules_snapshot={"min_years": 5}, engine_version="1", items=items,
    )
    with engine.begin() as conn:
        record_deterministic_evaluations(conn, **(kw | over))


def _all(engine: Engine, table: Table) -> list[tuple[Any, ...]]:
    """Every column of every row but the time it was written, as SQLite holds it: through the JSON
    type a stored `null` and an SQL NULL both read as None."""
    names = ", ".join(c.name for c in table.c if c.name != "created_at")
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(f"SELECT {names} FROM {table.name} ORDER BY 1, 2")
        return [tuple(r) for r in rows]


def _requirement(text: str, *quotes: str) -> RequirementItem:
    return RequirementItem(
        requiredness="preferred", requirement_text=text, jd_locator={"span": [1, 2]},
        disposition="unmet", rule_id="r", rationale=f"why {text}",
        support=[SupportItem({"field": q}, q, "explicit") for q in quotes],
    )


def test_a_batch_writes_the_rows_that_one_call_a_posting_writes(
    engine: Engine, version_id: int, tmp_path: Path
) -> None:
    """T575. Every column of all five tables, ids included. One posting has a requirement with no
    support, one has no requirement at all, one has several of each."""
    versions = _more_versions(engine, version_id, 2)
    items = [
        DeterministicEvaluation(versions[0], "fp-0", "uncertain", _requirements()),
        DeterministicEvaluation(versions[1], "fp-1", "eligible", ()),
        DeterministicEvaluation(
            versions[2], "fp-2", "ineligible",
            [_requirement("a", "a1", "a2", "a3"), _requirement("b"), _requirement("c", "c1")],
        ),
    ]
    run_id = ensure_run(engine, None)
    source = engine.raw_connection()
    (tmp_path / "single").mkdir()
    single = get_engine(tmp_path / "single")
    target = single.raw_connection()
    source.driver_connection.backup(target.driver_connection)  # type: ignore[union-attr]
    source.close()
    target.close()

    _batch(engine, items, run_id=run_id)
    for item in items:
        with single.begin() as conn:
            record_evaluation(conn, **_kw(
                item.posting_version_id, input_fingerprint=item.input_fingerprint,
                verdict=item.verdict, score=None, requirements=item.requirements, run_id=run_id,
            ))

    counts = {}
    for table in (
        eligibility_snapshots, eligibility_inputs, eligibility_evaluations,
        eligibility_requirements, eligibility_support,
    ):
        assert _all(engine, table) == _all(single, table), table.name
        counts[table.name] = len(_all(engine, table))
    assert counts == {
        "eligibility_snapshots": 2, "eligibility_inputs": 3, "eligibility_evaluations": 3,
        "eligibility_requirements": 5, "eligibility_support": 6,
    }


def test_a_batch_leaves_an_evaluation_that_is_already_there_alone(
    engine: Engine, version_id: int
) -> None:
    """The insert decides. The known posting keeps its verdict, its requirements and the run that
    first produced it; its new neighbour in the same batch is written in full."""
    known, new = _more_versions(engine, version_id, 1)
    first_run, second_run = ensure_run(engine, None), ensure_run(engine, None)
    assert first_run != second_run
    _batch(
        engine, [DeterministicEvaluation(known, "fp-k", "eligible", [_requirement("old", "q")])],
        run_id=first_run,
    )
    _batch(
        engine,
        [
            DeterministicEvaluation(new, "fp-n", "uncertain", [_requirement("fresh", "f")]),
            DeterministicEvaluation(
                known, "fp-k", "ineligible", [_requirement("x", "x"), _requirement("y", "y")]
            ),
        ],
        run_id=second_run,
    )
    with engine.connect() as conn:
        for version, verdict, run_id, texts in (
            (known, "eligible", first_run, ["old"]), (new, "uncertain", second_run, ["fresh"]),
        ):
            (row,) = get_evaluations(conn, version)
            assert (row.verdict, row.run_id) == (verdict, run_id)
            assert [r.requirement_text for r in get_requirements(conn, row.id)] == texts
    assert len(_all(engine, eligibility_support)) == 2


def test_a_batch_under_a_new_engine_version_reuses_the_inputs_and_keeps_its_own_order(
    engine: Engine, version_id: int
) -> None:
    """The delivered postings stand first in a pass, whatever order their inputs were stored in."""
    items = [
        DeterministicEvaluation(v, f"fp-{v}", "uncertain", [_requirement("a", "q")])
        for v in _more_versions(engine, version_id, 2)
    ]
    _batch(engine, items)
    _batch(engine, [items[2], items[0], items[1]], engine_version="2")
    assert len(_all(engine, eligibility_inputs)) == 3
    with engine.connect() as conn:
        judged = conn.execute(
            select(eligibility_evaluations.c.engine_version, eligibility_inputs.c.posting_version_id)
            .join(eligibility_inputs, eligibility_inputs.c.id == eligibility_evaluations.c.input_id)
            .order_by(eligibility_evaluations.c.id)
        ).all()
    first, second, third = (item.posting_version_id for item in items)
    assert [tuple(r) for r in judged] == [
        ("1", first), ("1", second), ("1", third), ("2", third), ("2", first), ("2", second),
    ]
    assert len(_all(engine, eligibility_requirements)) == 6


def test_a_batch_keeps_each_quote_with_its_own_requirement_past_one_page(
    engine: Engine, version_id: int
) -> None:
    """SQLAlchemy sends at most 1,000 rows a statement, and SQL promises no order for the ids it
    returns: each quote must hang on the requirement, and the posting, that it was given with."""
    versions = _more_versions(engine, version_id, 2)
    _batch(engine, [
        DeterministicEvaluation(
            v, f"fp-{v}", "uncertain", [_requirement(f"{v}/{i}", f"{v}/{i}") for i in range(700)]
        )
        for v in reversed(versions)
    ])
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                eligibility_inputs.c.posting_version_id, eligibility_requirements.c.ordinal,
                eligibility_requirements.c.requirement_text, eligibility_support.c.evidence_quote,
            )
            .join(eligibility_evaluations,
                  eligibility_evaluations.c.input_id == eligibility_inputs.c.id)
            .join(eligibility_requirements,
                  eligibility_requirements.c.evaluation_id == eligibility_evaluations.c.id)
            .join(eligibility_support,
                  eligibility_support.c.requirement_id == eligibility_requirements.c.id)
        ).all()
    assert sorted(tuple(r) for r in rows) == [
        (v, i, f"{v}/{i}", f"{v}/{i}") for v in sorted(versions) for i in range(700)
    ]
