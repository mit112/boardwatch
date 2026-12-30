"""T451: an employer's own application limit holds the extra leads and never decides one.

Every sentence below is copied from a posting that was open on 2026-12-21. The expected counts and
periods are read off the sentence, and the expected holds off the owner's rulings of that day: keep
the best leads up to the limit, hold the rest, and count only applications to jobs that state one.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from sqlalchemy import Connection, Engine, insert, select, update

from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings, load_settings
from boardwatch.delivery import api
from boardwatch.delivery.answers import RESUME_FILENAME
from boardwatch.delivery.api import (
    ApiContext,
    detail_payload,
    gaps_panel_payload,
    queue_payload,
)
from boardwatch.delivery.queue import standing_queue_rows
from boardwatch.rank.application_limit import (
    EMPLOYER_GROUPS_FILENAME,
    ActiveCap,
    ApplicationLimit,
    GroupPlaces,
    Period,
    load_employer_groups,
    read_application_limit,
)
from boardwatch.store import delivery_queries
from boardwatch.store.application_limit_queries import SlateLimits
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import delivered_unapplied, lane_decision, queue_detail
from boardwatch.store.ledger_queries import record_disposition
from boardwatch.store.owner_holds import hold_job
from boardwatch.store.posting_blobs import insert_posting, update_posting
from boardwatch.store.queries import save_profile
from boardwatch.store.queue_state import (
    mark_job_manual,
    mark_job_reported,
    mark_job_skipped,
    unmark_job_skipped,
)
from boardwatch.store.tables import (
    applications,
    artifacts,
    companies,
    jobs,
    posting_versions,
    postings,
)
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_gaps_payload import RESUME

NOW = utcnow()
TWO = "Candidates can apply to a maximum of two positions and will be considered for jobs in the order you apply."
PAD = "You will build services in Python. Python is required. "


# ------------------------------------------------------------------------------------ the reader


@pytest.mark.parametrize(
    ("sentence", "count", "days"),
    [
        (TWO, 2, None),
        ("Candidates may apply to a maximum of two positions across Our Company and its affiliates globally.", 2, None),
        ("Each applicant can only apply to at most TWO positions, please prioritize your 1st choice.", 2, None),
        ("Candidates should submit applications for a maximum of two positions.", 2, None),
        ("**Application Limit:** Candidates may submit no more than 3 applications in any 90 days.", 3, 90),
        ("Candidates may submit up to 9 active applications within a 60-day period.", 9, 60),
        ("Candidates may submit up to 5 applications during any rolling 30-day period.", 5, 30),
        ("Candidates are limited to three (3) applications within a 30-day period.", 3, 30),
        ("Candidates are limited to 6 applications within a 90-day period, and applications beyond that limit will be automatically rejected.", 6, 90),
        ("While you can apply to up to three roles within 30 days, prioritizing your top choice is recommended.", 3, 30),
        # A month is 31 days and a year 365, so a period is never cut short.
        ("Candidates may submit a maximum of 3 applications within a 6-month period.", 3, 186),
        ("please consider applying for a maximum of 3 roles within 12 months to ensure you are not duplicating efforts.", 3, 372),
        ("please limit yourself to two applications within a six-month period.", 2, 186),
        ("Please only apply to a maximum of 2 roles at a time, any applicants who apply to more then 2 roles within a 6 month period will be disqualified", 2, 186),
        ("We can only consider one application in 30 days.", 1, 30),
        ("Please note we accept only one application per candidate.", 1, None),
        ("please avoid applying more than once every 6 months.", 1, 186),
    ],
)
def test_a_stated_limit_is_read_with_its_period(sentence: str, count: int, days: int | None) -> None:
    limit = read_application_limit(f"{PAD}\n{sentence}\nWe were founded 12 years ago.")
    assert limit is not None
    assert (limit.count, limit.window_days) == (count, days)


@pytest.mark.parametrize(
    "sentence",
    [
        # A limit on something other than the employer's jobs.
        "Applicants are unable to submit more than one application to an individual posting.",
        "we do ask that you make only one application to the Airbus Global Graduate Programme.",
        "Please apply to only one territory job post (East, Central, West).",
        "You may submit no more than one application per job posting.",
        "Candidates can apply to a maximum of one position in the 2027 Graduate Programme.",
        "We accept one application per candidate for each vacancy.",
        "Candidates may submit up to 2 applications per position.",
        "You will be presented with the opportunity to attach up to five (5) documents.",
        # A convenience, and a statement that there is no limit.
        "We're hiring for one position across multiple locations - you only need to apply once.",
        "There is no limit on the number of positions you can apply for, however you can only progress in the selection process for one position at a time.",
        "You may apply more than once, but the most recent application is the only one that will be used.",
        # Four, not three; and a limit that a rejection frees, which the record cannot show.
        "You can apply for one primary role and up to 3 additional roles.",
        "we kindly ask candidates to limit their applications to 3 open requisitions at any given time.",
        # The job's own work.
        "Serve as the accountable engineer or technical owner for up to three assigned applications.",
        "Provides expert level configuration services for up to ten applications on multiple platforms.",
        "Candidates are limited to 3 times of employment.",
    ],
)
def test_wording_that_is_not_an_employer_wide_limit_reads_as_none(sentence: str) -> None:
    assert read_application_limit(f"{PAD}\n{sentence}\n") is None


def test_the_quote_is_the_whole_sentence_in_its_own_case_and_nothing_around_it() -> None:
    limit = read_application_limit(f"{PAD}{TWO} The application limit is global.")
    assert limit is not None
    assert limit.quote == TWO


def test_a_letter_that_changes_length_when_lowered_does_not_break_the_reader() -> None:
    limit = read_application_limit(f"Office: \u0130stanbul. {TWO}")
    assert limit is not None and limit.count == 2


# ------------------------------------------------------------------------- groups and counting


GROUPS = "bytedance: [ByteDance, TikTok, TikTok USDS JV, TikTok USDS Joint Venture]\n"


def test_the_users_groups_share_one_limit_and_nobody_else_does(tmp_path: Path) -> None:
    (tmp_path / EMPLOYER_GROUPS_FILENAME).write_text(GROUPS, encoding="utf-8")
    employers = load_employer_groups(tmp_path)
    names = ("TikTok", "TikTok Inc.", "ByteDance", "TikTok USDS JV", "TikTok USDS Joint Venture")
    assert {employers.key(name) for name in names} == {"group:bytedance"}
    assert employers.key("Robinhood") == "company:robinhood"


def test_without_the_file_each_company_counts_on_its_own(tmp_path: Path) -> None:
    employers = load_employer_groups(tmp_path)
    assert employers.key("TikTok Inc.") == employers.key("TikTok") != employers.key("ByteDance")


@pytest.mark.parametrize(
    "text",
    ["- TikTok\n", "[]\n", "bytedance: TikTok\n", "a: [TikTok]\nb: [TikTok Inc.]\n", "a: [TikTok\n"],
)
def test_a_malformed_groups_file_reads_as_none_and_the_ranker_says_so(
    engine: Engine, data_dir: Path, text: str
) -> None:
    (data_dir / EMPLOYER_GROUPS_FILENAME).write_text(text, encoding="utf-8")
    employers = load_employer_groups(data_dir)
    assert employers.problem is not None and not employers.group_of
    with engine.begin() as conn:
        lead, _ = _post(conn, "TikTok", age=1)
    out = StringIO()
    results = rank_open_postings(
        engine, Settings(data_dir=data_dir, config_dir=data_dir), output_console=Console(file=out)
    )
    assert [p.posting_id for p in results.visible] == [lead]
    assert "employer-groups.yaml is unusable" in out.getvalue()


def test_places_are_counted_inside_the_limits_own_period() -> None:
    limit = ApplicationLimit(count=2, window_days=90, quote="")
    inside, outside = NOW - timedelta(days=90), NOW - timedelta(days=90, seconds=1)
    assert GroupPlaces(applied=[inside, inside]).full(limit, NOW)
    assert not GroupPlaces(applied=[inside, outside]).full(limit, NOW)
    assert GroupPlaces(applied=[inside], waiting=1).full(limit, NOW)
    # No recorded date: it cannot be placed in the period.
    assert not GroupPlaces(applied=[None, None]).full(limit, NOW)


def test_a_limit_with_no_period_opens_again_after_a_year() -> None:
    limit = ApplicationLimit(count=1, window_days=None, quote="")
    assert GroupPlaces(applied=[NOW - timedelta(days=364)]).full(limit, NOW)
    assert not GroupPlaces(applied=[NOW - timedelta(days=366)]).full(limit, NOW)


# ------------------------------------------------------------------------------ standing leads


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "data"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(root))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(root))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    write_bundled_role_taxonomy(root)
    (root / EMPLOYER_GROUPS_FILENAME).write_text(GROUPS, encoding="utf-8")
    return root


@pytest.fixture()
def engine(data_dir: Path) -> Engine:
    eng = get_engine(data_dir)
    ensure_schema(eng)
    with eng.begin() as conn:
        save_profile(
            conn, text="Backend engineer.", target_titles=["software engineer"], exclude_titles=[],
            locations=[], remote_only=False, skills=["python"], taxonomy_version="t",
            resume_max_pages=1,
        )
    return eng


def _post(
    conn: Connection, company: str, *, age: int, body: str = TWO,
    title: str = "Software Engineer", url: str | None = None,
) -> tuple[int, int]:
    """(posting id, job id) of an open posting. A smaller `age` in days scores higher."""
    n = len(conn.execute(select(postings.c.id)).all())
    company_id = conn.execute(
        select(companies.c.id).where(companies.c.name == company)
    ).scalar_one_or_none() or int(conn.execute(insert(companies).values(
        name=company, provider="greenhouse", slug=company.lower().replace(" ", "-"),
        source="user", watched=True,
    )).inserted_primary_key[0])
    job_id = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    # A distinct title and body each, so neither the slate cap nor the cluster cap can fire.
    text = f"{PAD}{body} Team {n}."
    posting_id = int(insert_posting(
        conn, company_id=company_id, job_id=job_id, provider_posting_id=f"p{n}",
        title=f"{title}, Team {n}", normalized_title=f"{title} team {n}".lower(),
        url=url or f"https://boards.test/{n}", locations_json=["Boston, MA"],
        remote_policy="onsite", posted_at=NOW - timedelta(days=age), first_seen_at=NOW,
        last_seen_at=NOW, status="open", consecutive_missing=0, content_hash=f"h{n}",
        body_text=text,
    ))
    conn.execute(insert(posting_versions).values(
        posting_id=posting_id, content_hash=f"h{n}", body_text=text, captured_at=NOW,
        capture_reason="new",
    ))
    return posting_id, job_id


def _deliver(conn: Connection, company: str, *, age: int, **kwargs: str) -> tuple[int, int]:
    posting_id, job_id = _post(conn, company, age=age, **kwargs)
    version_id = conn.execute(
        select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
    ).scalar_one()
    conn.execute(insert(artifacts).values(
        posting_version_id=version_id, kind="resume_tailored", uri=f"/out/{posting_id}.typ",
        generator="boardwatch.tailor", media_type="text/x-typst", meta_json={},
        created_at=NOW + timedelta(seconds=posting_id), run_id=None,
    ))
    return posting_id, job_id


@pytest.fixture(autouse=True)
def _every_lead_is_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    """A current `eligible` for every lead, so the apply lane is where each would otherwise be."""
    from boardwatch.store import delivery_queries

    monkeypatch.setattr(
        delivery_queries, "current_verdicts",
        lambda conn, version_ids, *_: {
            int(row.posting_id): "eligible"
            for row in conn.execute(
                select(posting_versions.c.posting_id).where(posting_versions.c.id.in_(version_ids))
            )
        },
    )


def _held(engine: Engine, *, skipped: set[int] | None = None) -> set[int]:
    with engine.connect() as conn:
        return {
            row.posting_id
            for row in delivered_unapplied(conn, skipped=skipped or set())
            if lane_decision(row).reason == "application_limit_reached"
        }


def test_the_best_leads_up_to_the_limit_stay_and_the_rest_are_held(engine: Engine) -> None:
    """Four affiliate names, one limit of two. Delivery order is the REVERSE of page order, so
    keeping the newest or the oldest delivery keeps the wrong pair."""
    with engine.begin() as conn:
        worst, _ = _deliver(conn, "ByteDance", age=300)
        third, _ = _deliver(conn, "TikTok Inc.", age=90)
        best, _ = _deliver(conn, "TikTok", age=1)
        second, _ = _deliver(conn, "TikTok USDS JV", age=30)
        other, _ = _deliver(conn, "Robinhood", age=400)
        silent, _ = _deliver(conn, "TikTok", age=400, body="No limit here.")
    assert _held(engine) == {worst, third}


def test_a_held_lead_returns_when_a_kept_one_is_skipped_or_closes(engine: Engine) -> None:
    with engine.begin() as conn:
        best, best_job = _deliver(conn, "TikTok", age=1)
        second, _ = _deliver(conn, "TikTok", age=30)
        third, _ = _deliver(conn, "ByteDance", age=90)
    assert _held(engine) == {third}
    with engine.begin() as conn:
        mark_job_skipped(conn, job_id=best_job, at=NOW)
    # Whether or not the caller withholds the skipped job, the answer is the same.
    assert _held(engine) == _held(engine, skipped={best_job}) == set()
    with engine.begin() as conn:
        unmark_job_skipped(conn, job_id=best_job)
    assert _held(engine) == {third}
    with engine.begin() as conn:
        mark_job_reported(conn, job_id=best_job, at=NOW)
    assert _held(engine) == set()


def test_a_closed_lead_holds_no_place(engine: Engine) -> None:
    with engine.begin() as conn:
        best, _ = _deliver(conn, "TikTok", age=1)
        _deliver(conn, "TikTok", age=30)
        third, _ = _deliver(conn, "TikTok", age=90)
    assert _held(engine) == {third}
    with engine.begin() as conn:
        update_posting(conn, best, {"status": "closed", "closed_at": NOW})
    assert _held(engine) == set()


def test_a_lead_held_for_another_reason_uses_no_place_and_keeps_that_reason(engine: Engine) -> None:
    with engine.begin() as conn:
        nurse, _ = _deliver(conn, "TikTok", age=1, title="Registered Nurse")
        first, _ = _deliver(conn, "TikTok", age=30)
        second, _ = _deliver(conn, "TikTok", age=60)
        third, _ = _deliver(conn, "TikTok", age=90)
    assert _held(engine) == {third}
    with engine.connect() as conn:
        reasons = {r.posting_id: lane_decision(r).reason
                   for r in delivered_unapplied(conn, skipped=set())}
    assert reasons[nurse] == "role_vetoed"


def test_a_second_copy_of_one_requisition_uses_no_place(engine: Engine) -> None:
    """The queue files the copy away, so counting it would leave one of the two places empty."""
    url = "https://statestreet.wd1.myworkdayjobs.com/{}/job/Boston/Engineer_R-785495"
    with engine.begin() as conn:
        _deliver(conn, "TikTok", age=1, url=url.format("Global"))
        _deliver(conn, "ByteDance", age=2, url=url.format("Campus"))
        third, _ = _deliver(conn, "TikTok", age=60)
        fourth, _ = _deliver(conn, "TikTok", age=90)
    assert _held(engine) == {fourth}


def test_an_apply_by_hand_lead_neither_uses_a_place_nor_is_held(engine: Engine) -> None:
    with engine.begin() as conn:
        by_hand, by_hand_job = _deliver(conn, "TikTok", age=1)
        _deliver(conn, "TikTok", age=30)
        _deliver(conn, "TikTok", age=60)
        fourth, _ = _deliver(conn, "TikTok", age=90)
        mark_job_manual(conn, job_id=by_hand_job, at=NOW)
    assert _held(engine) == {fourth}


def _apply(conn: Connection, job_id: int, *, at: datetime) -> int:
    return int(conn.execute(insert(applications).values(
        job_id=job_id, attempt_no=1, status="applied", created_at=NOW, updated_at=NOW,
        submitted_at=at,
    )).inserted_primary_key[0])


def _set_status(conn: Connection, application_id: int, status: str) -> None:
    conn.execute(
        update(applications).where(applications.c.id == application_id).values(status=status)
    )


def test_only_an_application_to_a_job_that_states_the_limit_uses_a_place(engine: Engine) -> None:
    with engine.begin() as conn:
        first, _ = _deliver(conn, "TikTok", age=1)
        second, _ = _deliver(conn, "TikTok", age=30)
        for _ in range(3):
            _, silent = _post(conn, "TikTok", age=5, body="No limit here.")
            _apply(conn, silent, at=NOW - timedelta(days=5))
    assert _held(engine) == set()
    with engine.begin() as conn:
        # Applied elsewhere, never delivered, under an affiliate's name.
        _, stating = _post(conn, "ByteDance", age=5)
        application = _apply(conn, stating, at=NOW - timedelta(days=5))
    assert _held(engine) == {second}
    with engine.begin() as conn:
        _set_status(conn, application, "rejected")
    assert _held(engine) == {second}, "a rejected application was still an application"
    with engine.begin() as conn:
        _set_status(conn, application, "withdrawn")
    assert _held(engine) == set()


def test_an_application_stops_counting_when_the_period_passes(engine: Engine) -> None:
    body = "Candidates may submit up to 2 applications within a 30-day period."
    with engine.begin() as conn:
        lead, _ = _deliver(conn, "Figma", age=1, body=body)
        jobs_ = [_post(conn, "Figma", age=5, body=body)[1] for _ in range(2)]
        for job in jobs_:
            _apply(conn, job, at=NOW - timedelta(days=29))
    assert _held(engine) == {lead}
    with engine.begin() as conn:
        conn.execute(update(applications).where(applications.c.job_id == jobs_[0]).values(
            submitted_at=NOW - timedelta(days=31)))
    assert _held(engine) == set()


def test_the_pane_and_the_list_give_one_answer_and_both_quote_the_limit(engine: Engine) -> None:
    with engine.begin() as conn:
        ids = [_deliver(conn, name, age=age)[0]
               for name, age in (("TikTok", 1), ("ByteDance", 30), ("TikTok", 90))]
    with engine.connect() as conn:
        listed = {r.posting_id: lane_decision(r).reason
                  for r in delivered_unapplied(conn, skipped=set())}
        for posting_id in ids:
            detail = queue_detail(conn, posting_id)
            assert detail is not None
            assert lane_decision(detail.row).reason == listed[posting_id]
            assert detail.row.application_limit is not None
            assert detail.row.application_limit.quote.endswith("in the order you apply.")
    assert listed[ids[2]] == "application_limit_reached"


def test_every_reader_gives_one_answer_when_a_copys_holder_is_withheld(engine: Engine) -> None:
    """A and B are one requisition and A is owner-held, so sync does not list A. B is a copy all
    the same, and must not use a place in one reader and none in another."""
    url = "https://statestreet.wd1.myworkdayjobs.com/{}/job/Boston/Engineer_R-785495"
    with engine.begin() as conn:
        _, a_job = _deliver(conn, "TikTok", age=1, url=url.format("Global"))
        _deliver(conn, "ByteDance", age=2, url=url.format("Campus"))
        _deliver(conn, "TikTok", age=60)
        _deliver(conn, "TikTok", age=90)
        hold_job(conn, job_id=a_job, reason="owner: later", at=NOW)
    with engine.connect() as conn:
        synced = {r.job_id: lane_decision(r).lane for r in standing_queue_rows(conn)}
        listed = {r.job_id: lane_decision(r).lane for r in delivered_unapplied(conn, skipped=set())}
    assert synced and synced == {job: listed[job] for job in synced}


def test_the_pane_agrees_when_the_copys_holder_has_another_employers_name(engine: Engine) -> None:
    url = "https://statestreet.wd1.myworkdayjobs.com/{}/job/Boston/Engineer_R-785495"
    with engine.begin() as conn:
        _deliver(conn, "Talent Partner", age=1, url=url.format("Global"), body="No limit here.")
        _deliver(conn, "TikTok", age=2, url=url.format("Campus"))
        kept = [_deliver(conn, "TikTok", age=age)[0] for age in (60, 90)]
    assert _held(engine) == set()
    with engine.connect() as conn:
        for posting_id in kept:
            detail = queue_detail(conn, posting_id)
            assert detail is not None and lane_decision(detail.row).reason is None


def test_a_report_that_also_reads_applied_jobs_does_not_count_one_twice(engine: Engine) -> None:
    with engine.begin() as conn:
        _, applied_job = _deliver(conn, "TikTok", age=1)
        second, _ = _deliver(conn, "TikTok", age=30)
        _apply(conn, applied_job, at=NOW - timedelta(days=1))
    assert _held(engine) == set()
    with engine.connect() as conn:
        rows = delivered_unapplied(
            conn, skipped=set(), applied_too=True, delivered_since=NOW - timedelta(days=7)
        )
    assert {r.job_id for r in rows} > {applied_job}
    assert not any(r.application_limit_reached for r in rows)


def test_a_windowed_report_never_holds_a_posting_that_states_no_limit(engine: Engine) -> None:
    """One job, two deliveries: the older posting is silent and the newer one states the limit.
    The job is held on the list, and the report over the older window shows the silent posting."""
    with engine.begin() as conn:
        for age in (1, 2):
            _deliver(conn, "TikTok", age=age)
        silent, job = _deliver(conn, "TikTok", age=60, body="No limit here.")
        stating, own = _deliver(conn, "TikTok", age=60)
        update_posting(conn, stating, {"job_id": job})
        rival, _ = _deliver(conn, "TikTok", age=90)
        old, new = NOW - timedelta(days=30), NOW + timedelta(days=1)
        for posting_id, at in ((silent, old), (rival, old), (stating, new)):
            conn.execute(update(artifacts).where(
                artifacts.c.uri == f"/out/{posting_id}.typ").values(created_at=at))
    assert _held(engine) == {stating, rival}
    with engine.connect() as conn:
        rows = {r.posting_id: r.application_limit_reached for r in delivered_unapplied(
            conn, skipped=set(), delivered_before=NOW - timedelta(days=7))}
    assert rows == {silent: False, rival: True}


# ---------------------------------------------------------------------------------- the ranker


def _rank(engine: Engine, data_dir: Path, *, limit: int = 10) -> RankedResults:
    return rank_open_postings(engine, Settings(data_dir=data_dir, config_dir=data_dir), limit=limit)


def test_the_slate_takes_no_more_than_the_places_left_and_refills(
    engine: Engine, data_dir: Path
) -> None:
    """One place is used by a waiting lead, so one candidate is admitted, the next is held, and
    its slot goes to the lead behind it."""
    with engine.begin() as conn:
        standing, standing_job = _deliver(conn, "ByteDance", age=1)
        record_disposition(
            conn, standing_job, disposition="built", reason="lead_built", policy_version="v1",
            now=NOW,
        )
        first, _ = _post(conn, "TikTok", age=2)
        over, over_job = _post(conn, "TikTok Inc.", age=3)
        silent, _ = _post(conn, "TikTok", age=4, body="No limit here.")
        behind, _ = _post(conn, "Acme", age=5, body="No limit here.")
    results = _rank(engine, data_dir, limit=3)
    assert [p.posting_id for p in results.visible] == [first, silent, behind]
    assert results.hidden_application_limit == 1
    assert over_job not in results.surfaced_job_ids
    assert results.considered == (
        len(results.visible) + results.hidden_handled + results.hidden_application_limit
        + results.hidden_below_cutoff
    )
    with engine.begin() as conn:
        mark_job_skipped(conn, job_id=standing_job, at=NOW)
    assert over in [p.posting_id for p in _rank(engine, data_dir).visible]


def test_a_reopened_standing_lead_keeps_its_own_place(engine: Engine, data_dir: Path) -> None:
    """No `built` row hides these, as after `ledger reopen`: each ranks again while it stands."""
    with engine.begin() as conn:
        standing, _ = _deliver(conn, "TikTok", age=1)
        by_hand, by_hand_job = _deliver(conn, "TikTok", age=2)
        mark_job_manual(conn, job_id=by_hand_job, at=NOW)
        fresh, _ = _post(conn, "TikTok", age=3)
        over, _ = _post(conn, "TikTok", age=4)
    results = _rank(engine, data_dir)
    assert [p.posting_id for p in results.visible] == [standing, by_hand, fresh]
    assert results.hidden_application_limit == 1


def test_a_lead_below_the_cutoff_is_counted_there_and_not_against_the_limit(
    engine: Engine, data_dir: Path
) -> None:
    with engine.begin() as conn:
        for age in (2, 3, 4, 5):
            _post(conn, "TikTok", age=age)
    results = _rank(engine, data_dir, limit=2)
    assert (len(results.visible), results.hidden_application_limit) == (2, 0)
    assert results.hidden_below_cutoff == 2


def test_the_direct_share_report_sees_the_lead_the_limit_removed(
    engine: Engine, data_dir: Path
) -> None:
    """Without the trace the funnel would count that lead as neither removed nor delivered."""
    (data_dir / "apply-routes.toml").write_text(
        'auto_hosts = ["ashbyhq.com"]\nunresolved_hosts = ["linkedin.com"]\n', encoding="utf-8"
    )
    with engine.begin() as conn:
        for age in (2, 3, 4):
            _post(conn, "TikTok", age=age)
    settings = Settings(data_dir=data_dir, config_dir=data_dir, slate_direct_share=0.5)
    results = rank_open_postings(engine, settings, limit=10)
    tally = results.direct_share
    assert tally is not None and tally.state == "measured"
    assert results.hidden_application_limit == 1
    assert sum(n for (_, _, step), n in tally.removed.items()
               if step == "hidden_application_limit") == 1


def test_a_job_found_today_does_not_take_the_place_of_a_better_older_one(engine: Engine) -> None:
    """T489 puts new jobs first on the page; the owner ruled that the BEST leads keep the places."""
    with engine.begin() as conn:
        best, _ = _deliver(conn, "TikTok", age=1)
        second, _ = _deliver(conn, "TikTok", age=30)
        new, _ = _deliver(conn, "ByteDance", age=90)
        update_posting(conn, new, {"first_seen_at": utcnow()})
        for posting_id in (best, second):
            update_posting(conn, posting_id, {"first_seen_at": utcnow() - timedelta(days=60)})
    assert _held(engine) == {new}


# ------------------------------------------------------------------- the dates of a period (T561)


SEASON = Period(date(2026, 7, 1), date(2026, 12, 31))


def _local(day: date, hour: int = 12, minute: int = 0) -> datetime:
    """A time on the user's own clock, as the store keeps it (naive UTC)."""
    return datetime(day.year, day.month, day.day, hour, minute).astimezone(UTC).replace(tzinfo=None)


def _season_full(*, at: datetime, today: date, window: int | None = None) -> bool:
    limit = ApplicationLimit(count=1, window_days=window, quote="")
    return GroupPlaces(applied=[at], period=SEASON).full(limit, _local(today))


@pytest.mark.parametrize("today", [date(2026, 7, 1), date(2026, 12, 31)])
def test_inside_a_period_only_what_was_sent_from_its_first_day_counts(today: date) -> None:
    assert _season_full(at=_local(date(2026, 7, 1), 0, 0), today=today)
    assert not _season_full(at=_local(date(2026, 6, 30), 23, 59), today=today)


def test_the_places_come_back_the_day_after_a_period_ends() -> None:
    last = _local(date(2026, 12, 31), 23, 59)
    assert _season_full(at=last, today=date(2026, 12, 31))
    assert not _season_full(at=last, today=date(2027, 1, 1))
    assert _season_full(at=_local(date(2027, 1, 1), 0, 0), today=date(2027, 1, 1))


def test_a_period_left_in_the_file_does_not_hold_for_good() -> None:
    after = _local(date(2027, 1, 2))
    assert _season_full(at=after, today=date(2028, 1, 1))
    assert not _season_full(at=after, today=date(2028, 1, 4))


def test_before_a_period_starts_the_year_rule_stands() -> None:
    today = date(2026, 6, 30)
    assert _season_full(at=_local(today - timedelta(days=364)), today=today)
    assert not _season_full(at=_local(today - timedelta(days=366)), today=today)


def test_a_period_longer_than_a_year_replaces_the_year() -> None:
    limit = ApplicationLimit(count=1, window_days=None, quote="")
    long = Period(date(2025, 1, 1), date(2026, 12, 31))
    places = GroupPlaces(applied=[_local(date(2025, 2, 1))], period=long)
    assert places.full(limit, _local(date(2026, 12, 1)))


def test_the_ads_own_window_still_counts_inside_a_period() -> None:
    today = date(2026, 9, 15)
    assert _season_full(at=_local(today - timedelta(days=29)), today=today, window=30)
    assert not _season_full(at=_local(today - timedelta(days=31)), today=today, window=30)
    # Inside the ad's 30 days and before the period: the later start wins.
    early = date(2026, 7, 5)
    assert not _season_full(at=_local(date(2026, 6, 30)), today=early, window=30)


def _groups(data_dir: Path, *, period: str = "", active: str = "") -> None:
    extra = "".join(
        f"  {name}: {{{value}}}\n" for name, value in (("period", period), ("active", active)) if value
    )
    (data_dir / EMPLOYER_GROUPS_FILENAME).write_text(
        f"bytedance:\n  names: [ByteDance, TikTok]\n{extra}", encoding="utf-8"
    )


def test_a_period_in_the_file_frees_the_standing_leads(engine: Engine, data_dir: Path) -> None:
    today = date.today()
    with engine.begin() as conn:
        lead, _ = _deliver(conn, "TikTok", age=1)
        for _ in range(2):
            _, job = _post(conn, "ByteDance", age=5)
            _apply(conn, job, at=_local(today - timedelta(days=30)))
    over = f"from: {today - timedelta(days=60)}, to: {today - timedelta(days=1)}"
    running = f"from: {today - timedelta(days=60)}, to: {today}"
    _groups(data_dir, period=running)
    assert _held(engine) == {lead}
    _groups(data_dir, period=over)
    assert _held(engine) == set()


# ------------------------------------------------------------- a cap on open applications (T563)


SILENT = "No limit here."


def _cap(data_dir: Path, *, limit: int = 10, open_: int = 9, ago: int = 0) -> None:
    seen = date.today() - timedelta(days=ago)
    _groups(data_dir, active=f"limit: {limit}, open: {open_}, seen: {seen}")


def _three_silent(engine: Engine) -> list[tuple[int, int]]:
    """Best first by age, delivered in another order, none stating a limit."""
    with engine.begin() as conn:
        third = _deliver(conn, "TikTok", age=90, body=SILENT)
        best = _deliver(conn, "ByteDance", age=1, body=SILENT)
        second = _deliver(conn, "TikTok", age=30, body=SILENT)
    return [best, second, third]


def test_the_cap_keeps_the_best_leads_up_to_the_free_places(engine: Engine, data_dir: Path) -> None:
    (best, _), (second, _), (third, _) = _three_silent(engine)
    with engine.begin() as conn:
        other, _ = _deliver(conn, "Robinhood", age=400, body=SILENT)
    _cap(data_dir, open_=9)
    assert _held(engine) == {second, third}
    _cap(data_dir, open_=8)
    assert _held(engine) == {third}


@pytest.mark.parametrize("status", ["rejected", "withdrawn"])
def test_an_ended_application_gives_its_place_back(
    engine: Engine, data_dir: Path, status: str
) -> None:
    _, (second, _), (third, _) = _three_silent(engine)
    _cap(data_dir, open_=7, ago=3)
    with engine.begin() as conn:
        _, job = _post(conn, "TikTok", age=5, body=SILENT)
        application = _apply(conn, job, at=_local(date.today() - timedelta(days=1)))
        _set_status(conn, application, "interviewing")
    assert _held(engine) == {third}
    with engine.begin() as conn:
        _set_status(conn, application, status)
    assert _held(engine) == set()


def _cap_full(*, seen_ago: int, open_: int, applied: datetime | None = None) -> bool:
    today = date(2027, 3, 1)
    cap = ActiveCap(limit=1, open_on_seen=open_, seen=today - timedelta(days=seen_ago))
    return GroupPlaces(cap=cap, still_open=[applied]).full(None, _local(today))


def test_the_count_in_the_file_stops_counting_after_90_days() -> None:
    assert _cap_full(seen_ago=90, open_=1)
    assert not _cap_full(seen_ago=91, open_=1)


def test_an_application_stops_using_a_place_after_90_days() -> None:
    today = date(2027, 3, 1)
    assert _cap_full(seen_ago=200, open_=0, applied=_local(today - timedelta(days=90)))
    assert not _cap_full(seen_ago=200, open_=0, applied=_local(today - timedelta(days=91)))


def test_an_application_of_the_day_seen_is_already_in_the_count() -> None:
    seen = date(2027, 3, 1) - timedelta(days=3)
    assert not _cap_full(seen_ago=3, open_=0, applied=_local(seen, 23, 59))
    assert _cap_full(seen_ago=3, open_=0, applied=_local(seen + timedelta(days=1), 0, 0))
    assert not _cap_full(seen_ago=3, open_=0, applied=None)


def test_a_cap_and_an_ads_limit_both_bind(engine: Engine, data_dir: Path) -> None:
    """Three places under the cap and two under the ad's limit. The best lead states nothing, so it
    uses a place under the cap only; the ad's third is held and takes no place under the cap."""
    with engine.begin() as conn:
        silent_best, _ = _deliver(conn, "TikTok", age=1, body=SILENT)
        first, _ = _deliver(conn, "TikTok", age=10)
        second, _ = _deliver(conn, "TikTok", age=20)
        third, _ = _deliver(conn, "TikTok", age=30)
        silent_after, _ = _deliver(conn, "TikTok", age=40, body=SILENT)
        silent_last, _ = _deliver(conn, "TikTok", age=50, body=SILENT)
    _cap(data_dir, limit=4, open_=0)
    assert _held(engine) == {third, silent_last}
    _cap(data_dir, limit=1, open_=0)
    assert _held(engine) == {first, second, third, silent_after, silent_last}


def test_a_by_hand_or_skipped_lead_takes_no_place_under_a_cap(
    engine: Engine, data_dir: Path
) -> None:
    (best, best_job), (second, second_job), (third, _) = _three_silent(engine)
    _cap(data_dir, open_=9)
    with engine.begin() as conn:
        mark_job_manual(conn, job_id=best_job, at=NOW)
    assert _held(engine) == {third}
    with engine.begin() as conn:
        mark_job_skipped(conn, job_id=second_job, at=NOW)
    assert _held(engine) == set()


def test_a_windowed_report_holds_what_the_list_holds_under_a_cap(
    engine: Engine, data_dir: Path
) -> None:
    (best, _), (second, _), (third, _) = _three_silent(engine)
    _cap(data_dir)
    with engine.connect() as conn:
        rows = {r.posting_id: r.application_limit_reached for r in delivered_unapplied(
            conn, skipped=set(), delivered_before=NOW + timedelta(days=1))}
    assert rows == {best: False, second: True, third: True}


def test_the_page_says_why_a_capped_lead_is_under_a_limit(
    engine: Engine, data_dir: Path, tmp_path: Path
) -> None:
    with engine.begin() as conn:
        stating, _ = _deliver(conn, "TikTok", age=1)
        silent, _ = _deliver(conn, "TikTok", age=30, body=SILENT)
    _cap(data_dir, open_=9)
    cap = (
        "Your employer list allows 10 active applications at ByteDance; "
        f"9 were open on {date.today()}."
    )
    ctx = ApiContext(
        settings=load_settings(), out_root=tmp_path, queue_root=tmp_path, owner_name="Ada",
        platform="darwin",
    )
    with engine.connect() as conn:
        page = queue_payload(conn, ctx)
        listed = {row["posting_id"]: row for row in [*page["rows"], *page["review"]]}
        panes = {p: detail_payload(conn, ctx, p) for p in (stating, silent)}
    assert listed[silent]["application_limit"] == cap
    assert listed[stating]["application_limit"] == f"{TWO} {cap}"
    assert listed[silent]["review_reason"] == "application_limit_reached"
    assert listed[stating]["review_reason"] is None
    for posting_id, pane in panes.items():
        assert pane is not None
        for key in ("application_limit", "review_reason"):
            assert pane["row"][key] == listed[posting_id][key]


def test_the_ranker_gives_the_queues_answer_under_a_cap(engine: Engine, data_dir: Path) -> None:
    with engine.begin() as conn:
        posted = [_post(conn, "TikTok", age=age, body=SILENT)[0] for age in (2, 3, 4)]
    _cap(data_dir, open_=9)
    results = _rank(engine, data_dir)
    assert [p.posting_id for p in results.visible] == posted[:1]
    assert results.hidden_application_limit == 2
    with engine.begin() as conn:
        for posting_id in posted:
            version_id = conn.execute(
                select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
            ).scalar_one()
            conn.execute(insert(artifacts).values(
                posting_version_id=version_id, kind="resume_tailored",
                uri=f"/out/{posting_id}.typ", generator="boardwatch.tailor",
                media_type="text/x-typst", meta_json={}, created_at=NOW, run_id=None,
            ))
    assert _held(engine) == set(posted[1:])


def test_the_slate_counts_a_standing_capped_lead(engine: Engine, data_dir: Path) -> None:
    with engine.begin() as conn:
        _, standing_job = _deliver(conn, "ByteDance", age=1, body=SILENT)
        record_disposition(
            conn, standing_job, disposition="built", reason="lead_built", policy_version="v1",
            now=NOW,
        )
        first, _ = _post(conn, "TikTok", age=2, body=SILENT)
        _post(conn, "TikTok", age=3, body=SILENT)
    _cap(data_dir, open_=8)
    assert [p.posting_id for p in _rank(engine, data_dir).visible] == [first]


def test_a_company_under_no_rule_never_reads_the_standing_leads(
    engine: Engine, data_dir: Path
) -> None:
    with engine.begin() as conn:
        posting_id, job_id = _post(conn, "Robinhood", age=1, body=SILENT)
        version_id = conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
        ).scalar_one()
    _cap(data_dir)
    limits = SlateLimits(engine, Settings(data_dir=data_dir, config_dir=data_dir), now=utcnow())
    assert limits.admit(version_id, job_id, "Robinhood")
    assert limits._standing is None


# ---------------------------------------------------------------------- the file's mapping form


def test_a_group_may_state_names_a_period_and_a_cap(tmp_path: Path) -> None:
    (tmp_path / EMPLOYER_GROUPS_FILENAME).write_text(
        "a:\n  names: [Amazon, Twitch]\n"
        "  period: {from: 2026-07-01, to: 2026-07-01}\n"
        "  active: {limit: 1, open: 0, seen: 2026-07-01}\n"
        "b: {names: [Other]}\nc: [Third]\n",
        encoding="utf-8",
    )
    employers = load_employer_groups(tmp_path)
    assert employers.problem is None
    assert employers.key("Twitch") == "group:a" and employers.key("Third") == "group:c"
    stated = employers.rules["group:a"]
    assert stated.period == Period(date(2026, 7, 1), date(2026, 7, 1))
    assert stated.active == ActiveCap(limit=1, open_on_seen=0, seen=date(2026, 7, 1))
    assert employers.cap_sentence("Twitch") == (
        "Your employer list allows 1 active application at Amazon; 0 were open on 2026-07-01."
    )
    assert employers.cap_sentence("Other") is None and employers.cap_sentence("Third") is None


_OK_PERIOD = "period: {from: 2026-07-01, to: 2026-12-31}"
_OK_ACTIVE = "active: {limit: 10, open: 10, seen: 2026-01-01}"


@pytest.mark.parametrize(
    "group",
    [
        "{" + _OK_ACTIVE + "}",
        "{names: TikTok}",
        "{names: []}",
        "{names: [TikTok], cap: 3}",
        "{names: [TikTok], period: null}",
        "{names: [TikTok], period: {from: 2026-07-01}}",
        "{names: [TikTok], period: {from: 2026-07-01, to: 2026-12-31, days: 3}}",
        "{names: [TikTok], period: {from: soon, to: 2026-12-31}}",
        "{names: [TikTok], period: {from: 2026-07-01 10:00:00, to: 2026-12-31}}",
        "{names: [TikTok], period: {from: 2026-07-02, to: 2026-07-01}}",
        "{names: [TikTok], period: {from: 2026-02-30, to: 2026-12-31}}",
        "{names: [TikTok], active: 10}",
        "{names: [TikTok], active: {limit: 10, open: 10}}",
        "{names: [TikTok], active: {limit: 0, open: 0, seen: 2026-01-01}}",
        "{names: [TikTok], active: {limit: true, open: 0, seen: 2026-01-01}}",
        "{names: [TikTok], active: {limit: 10, open: -1, seen: 2026-01-01}}",
        "{names: [TikTok], active: {limit: 10, open: false, seen: 2026-01-01}}",
        "{names: [TikTok], active: {limit: 10, open: '3', seen: 2026-01-01}}",
        "{names: [TikTok], active: {limit: 10, open: 3, seen: yesterday}}",
        "{names: [TikTok], active: {limit: 10, open: 3, seen: 2999-01-01}}",
    ],
)
def test_a_wrong_mapping_reads_as_a_problem_and_holds_nothing(
    engine: Engine, data_dir: Path, group: str
) -> None:
    # A good group beside the bad one is dropped with it.
    (data_dir / EMPLOYER_GROUPS_FILENAME).write_text(
        f"good: {{names: [Acme], {_OK_PERIOD}, {_OK_ACTIVE}}}\nbad: {group}\n", encoding="utf-8"
    )
    employers = load_employer_groups(data_dir)
    assert employers.problem is not None
    assert not employers.group_of and not employers.rules
    with engine.begin() as conn:
        _deliver(conn, "Acme", age=1, body=SILENT)
    assert _held(engine) == set()


def test_the_gaps_panel_reads_the_limits_once_for_its_two_windows(
    engine: Engine, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T576. Each window has one lead that keeps a place and one past the limit of two."""
    (data_dir / RESUME_FILENAME).write_text(RESUME, encoding="utf-8")
    with engine.begin() as conn:
        for age, delivered in ((1, 1), (90, 1), (2, 40), (100, 40)):
            posting_id, _ = _deliver(conn, "TikTok", age=age)
            conn.execute(update(artifacts).where(artifacts.c.uri == f"/out/{posting_id}.typ")
                         .values(created_at=NOW - timedelta(days=delivered)))
    ctx = ApiContext(
        settings=load_settings(), out_root=tmp_path, queue_root=tmp_path, owner_name="Ada",
        platform="darwin",
    )
    reads: list[int] = []
    windows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    past, gaps = delivery_queries.past_application_limit, api.gaps_payload

    def counted(conn: Connection) -> set[int]:
        reads.append(1)
        return past(conn)

    def recorded(conn: Connection, ctx: ApiContext, **asked: Any) -> dict[str, Any]:
        payload = gaps(conn, ctx, **asked)
        windows.append((asked, payload))
        return payload

    with engine.connect() as conn:
        with monkeypatch.context() as patched:
            patched.setattr(delivery_queries, "past_application_limit", counted)
            patched.setattr(api, "past_application_limit", counted)
            patched.setattr(api, "gaps_payload", recorded)
            gaps_panel_payload(conn, ctx, days=30, now=NOW)
        assert len(reads) == 1
        assert len(windows) == 2
        for asked, payload in windows:
            assert payload["lanes"] == {"apply": 1, "review": 1, "closed": 0}
            alone = {key: value for key, value in asked.items() if key != "past_limit"}
            assert payload == gaps(conn, ctx, **alone)


def test_the_gaps_panel_asks_for_no_limits_before_a_window_needs_them(
    engine: Engine, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no résumé there is nothing to compare, and an unreadable file behind the limits must
    not take the place of that answer."""
    with engine.begin() as conn:
        _deliver(conn, "TikTok", age=1)

    def refused(conn: Connection) -> set[int]:
        raise AssertionError("the limits were read")

    monkeypatch.setattr(api, "past_application_limit", refused)
    ctx = ApiContext(
        settings=load_settings(), out_root=tmp_path, queue_root=tmp_path, owner_name="Ada",
        platform="darwin",
    )
    with engine.connect() as conn:
        assert gaps_panel_payload(conn, ctx, days=30, now=NOW)["problem"] == "no_resume"
