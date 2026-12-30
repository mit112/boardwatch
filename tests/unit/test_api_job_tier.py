"""`job_tier` on a served queue row: which jobs get one, and that each input reaches the rule.

The rule itself is `test_job_tiers.py`. Here a gold job is made of a real delivered lead, and each
test changes one thing about it.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import Connection, Engine

from boardwatch.core.clock import utcnow
from boardwatch.delivery import api
from boardwatch.delivery.api import ApiContext, detail_payload, queue_payload
from boardwatch.eligibility.facts import Facts, Policy
from boardwatch.rank.job_tiers import CONFIG_FILENAME
from boardwatch.store.queue_state import mark_job_manual, mark_job_not_senior
from boardwatch.store.tables import postings, profile
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_api_sponsor_seen import NEEDS, _index, served  # noqa: F401  (a fixture)
from tests.unit.test_web_server import (
    BLOCKING_FACTS,
    BLOCKING_POLICY,
    JD_ELIGIBLE,
    JD_INELIGIBLE,
    _deliver,
    _gate,
)

Served = tuple[Engine, ApiContext, Path]


@pytest.fixture(autouse=True)
def _software(served: Served) -> None:  # noqa: F811
    _, _, config_dir = served
    write_bundled_role_taxonomy(config_dir)


GOLD = {"tier": "gold", "reason": "new_grad_top"}


def _lead(
    conn: Connection, key: str, *, title: str = "Software Engineer, New Grad", gate: bool = True,
    fit: str = "yes", posted: int | None = 3, found: int = 1, body: str = JD_ELIGIBLE,
    url: str = "https://careers.example.test/apply", facts: Facts = NEEDS,
    policy: Policy = Policy(), mine: bool = False,  # noqa: B008  (frozen)
) -> int:
    posting_id, job_id = _deliver(
        conn, key, title=title, facts=facts, policy=policy, body=body, url=url
    )
    if mine:
        mark_job_manual(conn, job_id=job_id, at=utcnow())
    now = utcnow()
    conn.execute(update(postings).where(postings.c.id == posting_id).values(
        posted_at=None if posted is None else now - timedelta(days=posted, hours=1),
        first_seen_at=now - timedelta(days=found, hours=1),
    ))
    conn.execute(update(profile).values(target_seniority_band="entry"))
    if gate:
        _gate(
            conn, posting_id, body, "eligible", facts=facts, policy=policy, seniority_fit=fit,
            target_band="entry",
        )
    return posting_id


def _tiers(engine: Engine, ctx: ApiContext) -> dict[int, dict[str, str] | None]:
    with engine.connect() as conn:
        payload = queue_payload(conn, ctx)
    rows = payload["rows"] + payload["review"] + payload["manual"]
    return {row["posting_id"]: row.get("job_tier") for row in rows}


def _top(config_dir: Path, *names: str) -> None:
    listed = ", ".join(f'"{name}"' for name in names)
    (config_dir / CONFIG_FILENAME).write_text(f"top_employers = [{listed}]\n")


def test_each_condition_is_read_from_the_lead(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme gold", "Acme undated", "Acme old", "Acme unread", "Acme plain")
    with engine.begin() as conn:
        gold = _lead(conn, "gold")
        # No date from the employer: the day it was found counts.
        undated = _lead(conn, "undated", posted=None, found=2)
        old = _lead(conn, "old", posted=20)
        unread = _lead(conn, "unread", gate=False)
        plain = _lead(conn, "plain", title="Software Engineer")
        small = _lead(conn, "small")
    tiers = _tiers(engine, ctx)
    assert tiers[gold] == tiers[undated] == GOLD
    assert tiers[old] == {"tier": "silver", "reason": "new_grad_top_older"}
    assert tiers[unread] == {"tier": "bronze", "reason": "not_judged"}
    assert tiers[plain] == {"tier": "silver", "reason": "top_no_level"}
    assert tiers[small] == {"tier": "bronze", "reason": "new_grad_no_record"}


def test_every_row_names_its_kinds_of_work(served: Served) -> None:  # noqa: F811
    engine, ctx, _ = served
    with engine.begin() as conn:
        mobile = _lead(conn, "mobile", title="iOS Engineer")
        plain = _lead(conn, "plain", title="Software Engineer")
    with engine.connect() as conn:
        rows = {row["posting_id"]: row["kinds"] for row in queue_payload(conn, ctx)["rows"]}
        detail = detail_payload(conn, ctx, mobile)
    assert rows == {mobile: ["Mobile"], plain: []}
    assert detail is not None and detail["row"]["kinds"] == ["Mobile"]


def test_the_ads_own_sentence_counts_as_a_new_grad_job(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme said")
    body = JD_ELIGIBLE + "\nWe ask for 0 to 2 years of experience."
    with engine.begin() as conn:
        said = _lead(conn, "said", title="Software Engineer", body=body)
    assert _tiers(engine, ctx)[said] == GOLD


def test_a_year_in_the_ad_reaches_the_rule(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme rung", "Acme plain")
    body = JD_ELIGIBLE + "\n1+ years of professional software experience"
    with engine.begin() as conn:
        rung = _lead(conn, "rung", title="Software Engineer I", body=body)
        plain = _lead(conn, "plain", title="Software Engineer", body=body)
    tiers = _tiers(engine, ctx)
    assert tiers[rung] == tiers[plain] == {"tier": "silver", "reason": "top_a_year"}


def test_visa_filings_reach_the_rule(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    with engine.begin() as conn:
        files = _lead(conn, "hit")
    _index(config_dir, "acme hit")
    assert _tiers(engine, ctx)[files] == {"tier": "silver", "reason": "new_grad_smaller"}


def test_a_listed_staffing_firm_is_apart_and_shows_as_one(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    (config_dir / CONFIG_FILENAME).write_text('staffing_firms = ["Acme firm"]\n')
    with engine.begin() as conn:
        firm = _lead(conn, "firm")
    with engine.connect() as conn:
        rows = queue_payload(conn, ctx)["rows"]
    [row] = [row for row in rows if row["posting_id"] == firm]
    assert row["job_tier"] == {"tier": "staffing", "reason": "staffing"}
    assert row["staffing"] is True


def test_only_jobs_applied_to_by_hand_have_a_tier(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme auto", "Acme mine", "Acme held")
    (config_dir / "apply-routes.toml").write_text('auto_hosts = ["fills.example.test"]\n')
    auto_url = "https://fills.example.test/1"
    with engine.begin() as conn:
        auto = _lead(conn, "auto", url=auto_url)
        # The owner's own move to Apply by hand outranks the link.
        mine = _lead(conn, "mine", url=auto_url, mine=True)
        held = _lead(conn, "held", title="Marketing Manager")
    tiers = _tiers(engine, ctx)
    assert tiers[auto] is None
    assert tiers[mine] == GOLD
    assert tiers[held] is None


def test_a_job_read_above_level_is_in_doubt_unless_someone_says_otherwise(
    served: Served,  # noqa: F811
) -> None:
    """Only a job the owner moved to Apply by hand is still listed with such a reading. An ad that
    plainly takes beginners overrules it (T475), and so does the owner (T430)."""
    engine, ctx, config_dir = served
    _top(config_dir, "Acme senior", "Acme junior", "Acme grad", "Acme titled")
    (config_dir / "config.toml").write_text("[gate]\nseniority_hold = true\n")
    with engine.begin() as conn:
        senior = _lead(conn, "senior", title="Software Engineer", fit="no", mine=True)
        junior = _lead(conn, "junior", title="Software Engineer", fit="no", mine=True)
        grad = _lead(conn, "grad", fit="no", mine=True)
        # Held by its title, whatever its ad says of years.
        titled = _lead(
            conn, "titled", title="Senior Software Engineer", mine=True,
            body=JD_ELIGIBLE + "\nWe ask for 0 to 2 years of experience.",
        )
        job_id = conn.execute(select(postings.c.job_id).where(postings.c.id == junior)).scalar_one()
        mark_job_not_senior(conn, job_id=job_id, at=utcnow())
    tiers = _tiers(engine, ctx)
    assert tiers[senior] == tiers[titled] == {"tier": "bronze", "reason": "in_doubt"}
    assert tiers[junior] == {"tier": "silver", "reason": "top_no_level"}
    assert tiers[grad] == GOLD


@pytest.mark.parametrize("judged", [True, False])
def test_a_job_the_rules_reject_is_in_doubt(
    served: Served, judged: bool,  # noqa: F811
) -> None:
    engine, ctx, config_dir = served
    _top(config_dir, "Acme rejected")
    with engine.begin() as conn:
        rejected = _lead(
            conn, "rejected", body=JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY,
            mine=True, gate=judged,
        )
    with engine.connect() as conn:
        [row] = queue_payload(conn, ctx)["manual"]
    assert (row["posting_id"], row["verdict"]) == (rejected, "ineligible")
    assert row["judge_verdict"] == ("eligible" if judged else None)
    assert row["job_tier"] == {"tier": "bronze", "reason": "in_doubt"}


def test_a_moved_job_nobody_has_read_is_not_called_doubtful(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme new")
    with engine.begin() as conn:
        unread = _lead(conn, "new", gate=False, mine=True)
        # The rules read it under a policy that no longer stands, so nothing current has read it.
        changed = Policy(families={"work_auth": "ignore"}).model_dump(mode="json")
        conn.execute(update(profile).values(eligibility_policy_json=changed))
    with engine.connect() as conn:
        [row] = queue_payload(conn, ctx)["manual"]
    assert (row["posting_id"], row["review_reason"]) == (unread, "unevaluated")
    assert row["job_tier"] == {"tier": "bronze", "reason": "not_judged"}


def test_a_profile_that_targets_no_level_has_no_tiers(served: Served) -> None:  # noqa: F811
    engine, ctx, config_dir = served
    _top(config_dir, "Acme gold")
    with engine.begin() as conn:
        lead = _lead(conn, "gold")
        conn.execute(update(profile).values(target_seniority_band="any"))
    assert _tiers(engine, ctx)[lead] is None


@pytest.mark.parametrize(("text", "broken"), [('top_employers = ["Acme"]\n', False),
                                              ("top_employers = [\n", True)])
def test_the_page_is_told_when_the_lists_cannot_be_read(
    served: Served, text: str, broken: bool,  # noqa: F811
) -> None:
    engine, ctx, config_dir = served
    (config_dir / CONFIG_FILENAME).write_text(text)
    with engine.begin() as conn:
        lead = _lead(conn, "gold")
    with engine.connect() as conn:
        problem = queue_payload(conn, ctx)["job_tiers"]["problem"]
        detail = detail_payload(conn, ctx, lead)
    assert (problem is not None and CONFIG_FILENAME in problem) is broken
    assert detail is not None and "job_tier" not in detail["row"]



def test_a_second_list_build_reads_no_ad_again(
    served: Served, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    engine, ctx, config_dir = served
    _top(config_dir, "Acme said")
    monkeypatch.setattr(api, "_ENTRY_READINGS", None)
    read: list[str] = []
    real = api.says_entry

    def counting(title: str, *args: Any) -> bool:
        read.append(title)
        return real(title, *args)

    monkeypatch.setattr(api, "says_entry", counting)
    body = JD_ELIGIBLE + "\nWe ask for 0 to 2 years of experience."
    with engine.begin() as conn:
        said = _lead(conn, "said", title="Software Engineer", body=body)
    assert _tiers(engine, ctx)[said] == GOLD
    assert read == ["Software Engineer"]
    assert _tiers(engine, ctx)[said] == GOLD
    assert read == ["Software Engineer"]
