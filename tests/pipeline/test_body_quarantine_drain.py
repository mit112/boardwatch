"""The lane-body quarantine AND its drain, in one file because they ship in one change.

The standing rule this file exists to satisfy: *every quarantine needs a drain, designed in the
same change as the quarantine, running on both sides of the gate. A bucket without a scheduled
re-entry path is a leak.* A test that only proved rows go IN would be exactly that leak, so the
two drain tests below are written to FAIL if `drain_quarantine` is never called — each asserts
`reopened_at` is set and that the released body was judged in the SAME pass.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import Engine, event, insert, select

from boardwatch.cli import top_cmd
from boardwatch.core.settings import Settings
from boardwatch.eligibility import read
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import parse_policy
from boardwatch.eligibility.final_gate import gate_effort_key, record_gate_verdict
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.eligibility.preflight import engine_facts, run_eligibility
from boardwatch.lanes import quality
from boardwatch.llm.gate_judge import GATE_PROVIDER
from boardwatch.store import quarantine_queries, tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting, posting_body, posting_raw
from boardwatch.store.queries import get_profile
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_lane_body_precondition import JOBRIGHT_PAGE

CLEAN_BODY = """About the role
We are hiring a backend engineer to build payment services.
Responsibilities
Design and ship APIs used by every internal team.
Requirements
Strong Python. Experience operating production systems.
"""

_T0 = datetime(2026, 1, 1)


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    with eng.begin() as conn:
        conn.execute(
            insert(tables.profile).values(
                id=1, text="Backend engineer", skills_json=["Python"],
                taxonomy_version="v1", target_titles_json=[], exclude_titles_json=[],
                locations_json=[], remote_only=False, updated_at=_T0,
            )
        )
        conn.execute(
            insert(tables.companies).values(
                name="Acme", provider="greenhouse", slug="acme", source="user", watched=True
            )
        )
    return eng


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    return Settings(data_dir=tmp_path / "data", config_dir=cfg)


def _seed(
    engine: Engine, pid: str, body: str, title: str = "Backend Engineer"
) -> tuple[int, int]:
    """One posting and its first version. Returns (posting_id, posting_version_id)."""
    with engine.begin() as conn:
        job_id = int(
            conn.execute(insert(tables.jobs).values(created_at=_T0)).inserted_primary_key[0]
        )
        posting_id = int(
            insert_posting(conn,
                    company_id=1, job_id=job_id, provider_posting_id=pid, title=title,
                    normalized_title=title.lower(), url="https://example.test/j",
                    locations_json=["Remote"], remote_policy="remote", first_seen_at=_T0,
                    last_seen_at=_T0, status="open", consecutive_missing=0,
                    content_hash=f"h-{pid}", body_text=body,
                )
        )
        version_id = int(
            conn.execute(
                insert(tables.posting_versions).values(
                    posting_id=posting_id, content_hash=f"h-{pid}", body_text=body,
                    captured_at=_T0, capture_reason="new",
                )
            ).inserted_primary_key[0]
        )
    return posting_id, version_id


def _append_version(engine: Engine, posting_id: int, body: str) -> int:
    """What `scan/apply.py` does when a re-fetch moves the content hash."""
    with engine.begin() as conn:
        return int(
            conn.execute(
                insert(tables.posting_versions).values(
                    posting_id=posting_id, content_hash=f"h2-{posting_id}", body_text=body,
                    captured_at=_T0 + timedelta(days=1), capture_reason="revised",
                )
            ).inserted_primary_key[0]
        )


def _evaluated_versions(engine: Engine) -> set[int]:
    with engine.connect() as conn:
        return {
            int(v)
            for v in conn.execute(select(tables.eligibility_inputs.c.posting_version_id)).scalars()
        }


def _quarantine_rows(engine: Engine) -> dict[int, tuple[list[str], datetime | None]]:
    with engine.connect() as conn:
        return {
            int(row.posting_version_id): (list(row.markers_json), row.reopened_at)
            for row in conn.execute(select(tables.quarantined_bodies)).all()
        }


def test_a_foreign_body_is_withheld_from_the_rules_and_the_clean_one_is_not(
    engine: Engine, settings: Settings
) -> None:
    _, foreign_version = _seed(engine, "foreign", JOBRIGHT_PAGE)
    _, clean_version = _seed(engine, "clean", CLEAN_BODY)

    stats = run_eligibility(engine, settings)

    assert stats.quarantined == 1
    # The withheld body produced NO evaluation, so it can never contribute a quoted span.
    assert _evaluated_versions(engine) == {clean_version}
    markers, reopened_at = _quarantine_rows(engine)[foreign_version]
    assert reopened_at is None
    assert "h1b sponsor likely" in markers  # the markers are stored AS DATA


def test_the_posting_itself_is_untouched_by_the_quarantine(
    engine: Engine, settings: Settings
) -> None:
    """Fail-safe direction, asserted rather than described: closed for the VERDICT, open for
    the POSTING. A false positive must not silently delete or suppress a real job."""
    posting_id, _ = _seed(engine, "foreign", JOBRIGHT_PAGE)
    run_eligibility(engine, settings)
    with engine.connect() as conn:
        row = conn.execute(
            select(tables.postings, posting_body().label("body_text"), posting_raw().label("raw_json")).where(tables.postings.c.id == posting_id)
        ).one()
        dispositions = conn.execute(select(tables.job_dispositions)).all()
    assert row.status == "open"
    assert row.closed_at is None
    assert dispositions == []


def test_a_held_body_is_not_re_refused_on_every_later_run(
    engine: Engine, settings: Settings
) -> None:
    """`stats.quarantined` counts NEW refusals, not the standing bucket.

    The `~quarantined` anti-join in `_pending` is what makes this true. Without it the held
    body is re-loaded and re-refused every run, so the number an operator reads could never
    distinguish a fresh defect from the nine that were already there — and the batch the
    process pool is sized from would carry rows nothing intends to judge.
    """
    _seed(engine, "foreign", JOBRIGHT_PAGE)
    assert run_eligibility(engine, settings).quarantined == 1
    assert run_eligibility(engine, settings).quarantined == 0


def test_the_drain_releases_a_body_re_fetched_from_the_employers_own_board(
    engine: Engine, settings: Settings
) -> None:
    """DRAIN GUARD 1 — re-entry condition: a newer version exists.

    Fails if `drain_quarantine` never runs: `reopened_at` stays NULL and the bucket keeps a row
    that is no longer withholding anything.
    """
    posting_id, foreign_version = _seed(engine, "foreign", JOBRIGHT_PAGE)
    assert run_eligibility(engine, settings).quarantined == 1
    assert _evaluated_versions(engine) == set()

    clean_version = _append_version(engine, posting_id, CLEAN_BODY)
    stats = run_eligibility(engine, settings)

    assert stats.released == 1
    _markers, reopened_at = _quarantine_rows(engine)[foreign_version]
    assert reopened_at is not None, "the drain never ran: the bucket has no re-entry path"
    # Released AND judged in the SAME pass — the drain runs on both sides of the gate.
    assert _evaluated_versions(engine) == {clean_version}


def test_the_drain_releases_a_false_positive_when_the_catalog_is_corrected(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DRAIN GUARD 2 — re-entry condition: the catalog that refused it no longer does.

    Without this path a marker withdrawn after a false positive would leave every row it caused
    held forever, because their bodies never change. Fails if `drain_quarantine` never runs.
    """
    _, foreign_version = _seed(engine, "foreign", JOBRIGHT_PAGE)
    assert run_eligibility(engine, settings).quarantined == 1
    assert _evaluated_versions(engine) == set()

    # The operator's correction: the markers that misjudged this body leave the closed catalog.
    monkeypatch.setattr(quality, "_FOREIGN_BODY_MARKERS", ())
    stats = run_eligibility(engine, settings)

    assert stats.released == 1
    _markers, reopened_at = _quarantine_rows(engine)[foreign_version]
    assert reopened_at is not None, "the drain never ran: a false positive is held forever"
    assert _evaluated_versions(engine) == {foreign_version}


def test_a_released_row_is_re_held_on_the_SAME_version_without_a_new_one(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drain is not a one-way door, and releasing never DELETES the row.

    Driven entirely through the CATALOG, with no new posting version, which is the correction
    this test needed: appending a version made `record_quarantine` INSERT a second row, so the
    conflict branch — the one that must clear `reopened_at` on the row it already has — was
    never executed, and an upsert that preserved the old `reopened_at` passed.

    The sweep is keyed on the detector's fingerprint, so restoring the catalog is by itself
    enough to make the SAME version unchecked again and re-judge it.
    """
    _, foreign_version = _seed(engine, "foreign", JOBRIGHT_PAGE)
    run_eligibility(engine, settings)

    monkeypatch.setattr(quality, "_FOREIGN_BODY_MARKERS", ())
    run_eligibility(engine, settings)
    rows = _quarantine_rows(engine)
    assert len(rows) == 1
    assert rows[foreign_version][1] is not None, "the drain never released it"

    monkeypatch.undo()  # the marker is restored; the fingerprint returns to its old value
    stats = run_eligibility(engine, settings)

    assert stats.quarantined == 1, "the restored catalog must re-judge the SAME version"
    rows = _quarantine_rows(engine)
    assert len(rows) == 1, "a re-hold must update the released row, never insert a second"
    assert rows[foreign_version][1] is None, (
        "re-holding must CLEAR reopened_at: a row left reopened is a body the drain thinks it "
        "released while the precondition is refusing it"
    )


def test_an_edited_catalog_re_reaches_a_body_that_is_already_evaluated(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLOCKER: the marker catalog has to be EXECUTABLE, not decorative.

    `_pending` keys on profile, rules and engine version — none of which move when a marker is
    added — so a body that has already been evaluated is invisible to it forever. A precondition
    scoped to pending work therefore cannot apply an edited catalog to anything already judged,
    and a one-line marker edit would leave stored bodies governed indefinitely by the semantics
    of whatever catalog happened to run first.

    This body is EVALUATED first, under a catalog that passes it. Only then does the catalog
    change. Nothing about the eligibility identity moves.
    """
    _, version_id = _seed(engine, "clean", CLEAN_BODY)
    first = run_eligibility(engine, settings)
    assert first.quarantined == 0
    assert _evaluated_versions(engine) == {version_id}, "must be evaluated BEFORE the edit"

    # Catalog v2: two phrases this employer body genuinely contains. Nothing else changes —
    # same profile, same rules, same engine version, same posting version.
    monkeypatch.setattr(
        quality,
        "_FOREIGN_BODY_MARKERS",
        ("we are hiring a backend engineer", "design and ship apis"),
    )
    second = run_eligibility(engine, settings)

    assert second.quarantined == 1, (
        "an edited catalog must re-judge a body that already carries an evaluation; if this "
        "fails the catalog fingerprint is decorative"
    )
    markers, reopened_at = _quarantine_rows(engine)[version_id]
    assert reopened_at is None
    assert set(markers) == {"we are hiring a backend engineer", "design and ship apis"}


def test_a_body_is_not_re_swept_when_the_catalog_has_not_moved(
    engine: Engine, settings: Settings
) -> None:
    """The other half of the fingerprint contract: a PASS is durable.

    Without a persisted successful check the sweep would re-read every current body on every
    `top` invocation. The check row is what makes the corpus-wide pass a one-time cost.
    """
    _seed(engine, "clean", CLEAN_BODY)
    run_eligibility(engine, settings)
    with engine.connect() as conn:
        checked = conn.execute(select(tables.body_precondition_checks)).all()
    assert len(checked) == 1
    stamp = checked[0].checked_at

    run_eligibility(engine, settings)
    with engine.connect() as conn:
        again = conn.execute(select(tables.body_precondition_checks)).all()
    assert len(again) == 1
    assert again[0].checked_at == stamp, "an unchanged catalog must not re-check a passed body"


def test_a_sweep_reads_the_corpus_a_batch_at_a_time_and_judges_all_of_it(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a catalog edit the sweep is due the whole open corpus, several GB of text (T458)."""
    monkeypatch.setattr(quarantine_queries, "SWEEP_CHUNK", 2)
    foreign = {_seed(engine, f"foreign-{n}", JOBRIGHT_PAGE)[1] for n in range(3)}
    clean = {_seed(engine, f"clean-{n}", CLEAN_BODY)[1] for n in range(2)}
    bodies_per_read: list[int] = []

    def count_bodies(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if statement.startswith("SELECT posting_versions.id, posting_versions.body_text"):
            bodies_per_read.append(len(parameters))

    event.listen(engine, "before_cursor_execute", count_bodies)
    with engine.begin() as conn:
        assert quarantine_queries.sweep_bodies(conn, now=_T0) == len(foreign)
        assert quarantine_queries.unchecked_current_versions(conn) == []
    assert bodies_per_read == [2, 2, 1]
    assert set(_quarantine_rows(engine)) == foreign
    assert not clean & set(_quarantine_rows(engine))


@pytest.mark.parametrize("lane", ["rules", "judge"])
def test_a_verdict_read_from_a_withheld_body_does_not_hide_the_posting(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    """T458. The body was judged before the check learned to recognise it, so its stored
    `ineligible` quotes the bad text. The other posting is the control: same verdict, still hidden."""
    other_body = CLEAN_BODY.replace("We are hiring", "Come and join as")
    withheld, bad_version = _seed(engine, "bad", CLEAN_BODY)
    readable, good_version = _seed(engine, "good", other_body)
    stats = run_eligibility(engine, settings)
    assert stats.profile_hash is not None and stats.rules_hash is not None
    with engine.connect() as conn:
        profile = get_profile(conn)
    assert profile is not None
    facts = engine_facts(profile.eligibility_facts_json, settings.config_dir)
    catalog = load_rules(settings.config_dir)
    band = profile.target_seniority_band
    with engine.begin() as conn:
        if lane == "rules":  # rows are append-only, so the stored verdict is changed as it is read
            stored = read.current_evaluations
            monkeypatch.setattr(read, "current_evaluations", lambda *args: {
                vid: (eid, "ineligible") for vid, (eid, _) in stored(*args).items()
            })
        else:
            for version_id, body in ((bad_version, CLEAN_BODY), (good_version, other_body)):
                record_gate_verdict(
                    conn, posting_version_id=version_id, jd_text=body, facts=facts,
                    policy=parse_policy(profile.eligibility_policy_json), catalog=catalog,
                    verdict=OracleVerdict(str(version_id), "ineligible", "clearance",
                                          "Experience operating production systems", "high",
                                          seniority_fit="no"),
                    provider=GATE_PROVIDER, model=settings.gate.model,
                    effort=gate_effort_key(settings.gate.effort), target_band=band,
                )

    def verdicts() -> dict[int, str | None]:
        ids = [bad_version, good_version]
        with engine.connect() as conn:
            if lane == "rules":
                return read.current_verdicts(conn, ids, stats.profile_hash, stats.rules_hash)
            return read.current_gate_verdicts(
                conn, ids, facts, catalog, model=settings.gate.model,
                effort=gate_effort_key(settings.gate.effort), target_band=band,
            )

    assert verdicts() == {withheld: "ineligible", readable: "ineligible"}
    monkeypatch.setattr(
        quality, "_FOREIGN_BODY_MARKERS",
        ("we are hiring a backend engineer", "design and ship apis"),
    )
    with engine.begin() as conn:
        assert quarantine_queries.sweep_bodies(conn, now=_T0) == 1
    after = verdicts()
    assert after.get(withheld) is None
    assert after[readable] == "ineligible"
    if lane == "judge":
        with engine.connect() as conn:
            assert read.current_gate_seniority(
                conn, [bad_version, good_version], facts, model=settings.gate.model,
                target_band=band,
            ) == {readable: "no"}

    ranked = top_cmd.rank_open_postings(engine, settings, output_console=Console(quiet=True))
    assert [p.posting_id for p in ranked.visible] == [withheld]


def test_a_withheld_body_counts_as_unread_and_not_as_naming_no_skill(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T458. An unclear title whose body names no skill is dropped, but only when a body was read."""
    body = "Join our friendly team. You will help people every day and enjoy good company."
    posting_id, _ = _seed(engine, "unclear", body, title="Gardener")
    write_bundled_role_taxonomy(settings.config_dir)
    quiet = Console(quiet=True)
    before = top_cmd.rank_open_postings(engine, settings, output_console=quiet)
    assert (before.hidden_zero_signal, before.visible) == (1, [])

    monkeypatch.setattr(
        quality, "_FOREIGN_BODY_MARKERS", ("join our friendly team", "enjoy good company")
    )
    after = top_cmd.rank_open_postings(engine, settings, output_console=quiet)
    assert after.hidden_zero_signal == 0
    assert [p.posting_id for p in after.visible] == [posting_id]
