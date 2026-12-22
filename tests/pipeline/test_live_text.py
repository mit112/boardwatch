"""T453: a lead whose live page the eligibility rules reject is withheld, and nothing else moves."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select, update

from boardwatch.core.liveness import Liveness
from boardwatch.core.settings import load_settings
from boardwatch.eligibility.facts import Facts
from boardwatch.pipeline import live_text
from boardwatch.pipeline.live_text import reject_by_live_text
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.ledger_queries import load_dispositions
from boardwatch.store.queries import current_posting_versions
from tests.pipeline.test_liveness_withholds_dead_leads import (
    BODY,
    _budgeted_pipeline,
    _ready,
)

INTRO = (
    "<p>We are hiring a backend engineer to work on Python and PostgreSQL services.</p>"
    "<h2>Responsibilities</h2><ul><li>Build services</li><li>Run them</li></ul>"
    "<h2>Requirements</h2><ul>"
)
FILLER = "<p>You will write, review and operate services with a small team.</p>" * 15
#: The owner of this profile has one year, so the first ad is refused and the second is not.
REFUSED = INTRO + "<li>Minimum of 8 years of experience required.</li></ul>" + FILLER
WELCOME = INTRO + "<li>No experience required.</li></ul>" + FILLER


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _with_one_year(data_dir: Path, count: int) -> list[int]:
    ids = _ready(data_dir, count)
    with get_engine(data_dir).begin() as conn:
        conn.execute(
            update(tables.profile).values(
                eligibility_facts_json=Facts(total_years_experience=1).model_dump(mode="json"),
                eligibility_policy_json={"families": {"experience_years": "blocker"}},
            )
        )
    return ids


def _bodies(data_dir: Path, ids: list[int]) -> list[str]:
    with get_engine(data_dir).connect() as conn:
        versions = current_posting_versions(conn, ids)
    return [versions[posting_id].body_text for posting_id in ids]


def _reject(data_dir: Path, ads: dict[int, str]) -> set[int]:
    rejected, errors = reject_by_live_text(
        get_engine(data_dir), load_settings(data_dir=data_dir), ads
    )
    assert errors == []
    return rejected


def _shortlist_only(data_dir: Path, out_root: Path, top_n: int, prober):  # type: ignore[no-untyped-def]
    """A run whose death probe is off, so the page is first read for the shortlist."""
    return _budgeted_pipeline(data_dir, out_root, top_n, 0, prober)


def _alive(ads: dict[int, str]):  # type: ignore[no-untyped-def]
    def probe(posting_id: int, url: str) -> Liveness:
        return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200", ad_html=ads.get(posting_id))

    return probe


def test_only_the_text_the_rules_refuse_is_stored(env: Path) -> None:
    ids = _with_one_year(env, 3)

    assert _reject(env, {ids[0]: REFUSED, ids[1]: WELCOME}) == {ids[0]}

    refused, welcome, unread = _bodies(env, ids)
    assert "Minimum of 8 years" in refused
    assert (welcome, unread) == (BODY, BODY)


def test_a_watched_boards_text_is_its_scans_to_change(env: Path) -> None:
    ids = _with_one_year(env, 1)
    with get_engine(env).begin() as conn:
        conn.execute(update(tables.companies).values(watched=True))

    assert _reject(env, {ids[0]: REFUSED}) == set()
    assert _bodies(env, ids) == [BODY]


def test_an_unreadable_page_is_ignored(env: Path) -> None:
    """Too short for a job ad: the lanes' own body check refuses it before the rules see it."""
    ids = _with_one_year(env, 1)

    assert _reject(env, {ids[0]: "<p>Minimum of 8 years of experience required.</p>"}) == set()
    assert _bodies(env, ids) == [BODY]


def test_the_stored_posting_keeps_every_column_but_its_text(env: Path) -> None:
    ids = _with_one_year(env, 1)
    kept = [
        c for c in tables.postings.c if c.name not in ("content_hash", "body_trimmed_len")
    ]

    def row() -> tuple[object, ...]:
        with get_engine(env).connect() as conn:
            return tuple(conn.execute(select(*kept)).one())

    before = row()
    assert _reject(env, {ids[0]: REFUSED}) == set(ids)
    assert row() == before


def test_a_refused_lead_is_withheld_accounted_for_and_not_recorded_seen(
    env: Path, tmp_path: Path
) -> None:
    ids = _with_one_year(env, 2)
    summary = _shortlist_only(
        env, tmp_path / "apps", 2, _alive({ids[0]: REFUSED, ids[1]: WELCOME})
    )

    assert summary.fatal is None, summary.errors
    assert [lead.posting_id for lead in summary.tailored] == [ids[1]]
    assert summary.live_text_rejected_ids == [ids[0]]
    assert summary.dead_lead_ids == []
    payload = json.loads(summary.funnel.json_path.read_text(encoding="utf-8"))
    assert payload["reconciles"] is True
    assert payload["liveness"]["rejected_by_live_text"] == 1
    assert payload["liveness"]["dead"] == 0
    tailor = next(stage for stage in payload["stages"] if stage["name"] == "tailor")
    drops = {drop["reason"]: drop["count"] for drop in tailor["drops"]}
    assert drops["rejected_by_live_text"] == 1
    with get_engine(env).connect() as conn:
        job = conn.execute(
            select(tables.postings.c.job_id).where(tables.postings.c.id == ids[0])
        ).scalar_one()
        assert job not in load_dispositions(conn)


def test_a_day_whose_only_leads_are_refused_is_an_honest_empty_day(
    env: Path, tmp_path: Path
) -> None:
    ids = _with_one_year(env, 2)
    summary = _shortlist_only(env, tmp_path / "apps", 2, _alive(dict.fromkeys(ids, REFUSED)))

    assert summary.fatal is None, summary.errors
    assert summary.live_text_rejected_ids == ids
    assert summary.tailored == []


def test_the_next_run_reads_the_refusal_from_the_stored_text(env: Path, tmp_path: Path) -> None:
    ids = _with_one_year(env, 1)
    first = _shortlist_only(env, tmp_path / "one", 1, _alive({ids[0]: REFUSED}))
    assert first.live_text_rejected_ids == ids

    summary = _shortlist_only(env, tmp_path / "two", 1, _alive({}))

    assert summary.tailored == []
    assert summary.shortlist is not None and summary.shortlist.shortlisted == 0


def test_the_death_probes_pages_are_read_before_the_same_runs_eligibility_pass(
    env: Path, tmp_path: Path
) -> None:
    ids = _with_one_year(env, 1)
    summary = _budgeted_pipeline(env, tmp_path / "apps", 1, 5, _alive({ids[0]: REFUSED}))

    assert summary.live_text_swept == 1
    assert summary.live_text_rejected_ids == []  # never shortlisted: the pass read the new text
    assert summary.shortlist is not None and summary.shortlist.shortlisted == 0


def test_an_aggregators_page_is_ignored(env: Path) -> None:
    """The quarantine would withhold this body, so no verdict would ever follow the rejection."""
    ids = _with_one_year(env, 1)
    page = REFUSED + "<p>Apply on employer site</p><p>H1B sponsor likely</p>"

    assert _reject(env, {ids[0]: page}) == set()
    assert _bodies(env, ids) == [BODY]


def test_one_postings_fault_does_not_lose_the_rejections_around_it(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _with_one_year(env, 3)
    store = live_text.apply_refetched

    def failing(engine, raw, company_id, source_url):  # type: ignore[no-untyped-def]
        if raw.provider_posting_id == "p-1":
            raise OSError("disk")
        return store(engine, raw, company_id, source_url)

    monkeypatch.setattr(live_text, "apply_refetched", failing)

    rejected, errors = reject_by_live_text(
        get_engine(env), load_settings(data_dir=env), dict.fromkeys(ids, REFUSED)
    )

    assert rejected == {ids[0], ids[2]}
    assert len(errors) == 1 and str(ids[1]) in errors[0]
