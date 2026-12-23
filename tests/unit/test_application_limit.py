"""T451: an employer's own application limit holds the extra leads and never decides one.

Every sentence below is copied from a posting that was open on 2026-12-21. The expected counts and
periods are read off the sentence, and the expected holds off the owner's rulings of that day: keep
the best leads up to the limit, hold the rest, and count only applications to jobs that state one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import Connection, Engine, insert, select, update

from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import Settings
from boardwatch.delivery.queue import standing_queue_rows
from boardwatch.rank.application_limit import (
    EMPLOYER_GROUPS_FILENAME,
    ApplicationLimit,
    GroupPlaces,
    load_employer_groups,
    read_application_limit,
)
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
