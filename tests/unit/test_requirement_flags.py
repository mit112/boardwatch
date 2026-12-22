"""`eligibility.read.current_requirement_flags` — the DB read behind the delivery lane's three
requirement gates.

Seeds through `record_evaluation`, the production write path, so the flags are read back out of
rows written the way real ones are. This exists because the lane tests
(`test_review_gate.py`) pass the two booleans in LITERALLY: they pin what the router does with a
flag and say nothing about whether the flag is ever computed. A read that silently returned `{}`
would leave both new gates fully open and every one of those tests still green.

The three flags do not ask one question. The two `*_unconfirmed` flags ask which kind of
requirement was left UNRESOLVED; `no_requirement_rows` asks whether the extractor produced any
requirement row AT ALL, of any disposition and any requiredness. A body the catalog says nothing
about sets the third and neither of the first two, which is why it could not be carried on either
of them.

The two unconfirmed flags are deliberately asymmetric and each asymmetry is pinned below:

* experience takes `unmet` AND `unknown` — both mean "not confirmed satisfied", which is what the
  lane asks.
* the hard families take `unknown` ONLY. An `unmet` work_auth row makes the verdict `ineligible`,
  which has its own drain; counting it here would relabel that lead's hold.
* neither takes a non-`required` row. `engine.blocking` counts only `required` rows, so a
  `preferred` bar can never block, and holding a lead for one would be a hold on a requirement
  that cannot decide anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine, insert

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import engine_version, evaluate, write_evaluation
from boardwatch.eligibility.facts import Facts, Policy
from boardwatch.eligibility.hashing import build_identity
from boardwatch.eligibility.read import (
    NO_REQUIREMENT_FLAGS,
    current_check_counts,
    current_requirement_flags,
)
from boardwatch.eligibility.resolve import declared_fields
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.eligibility import RequirementItem, record_evaluation
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import companies, jobs, posting_versions
from tests.conftest import as_engine_reads

NOW = utcnow()
#: DERIVED, never pinned: `engine_version` is a digest that moves on any edit to a digested
#: module, and `current_evaluations` scopes to the CURRENT one. A literal here would select
#: nothing the day it drifts, and every assertion below would pass vacuously on an empty read.
PROFILE, RULES = "ph", "rh"


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path)
    ensure_schema(eng)
    return eng


def _version(conn, slug: str) -> tuple[int, int]:
    """(posting_id, posting_version_id) — the read keys BY POSTING, so both are needed."""
    cid = int(conn.execute(insert(companies).values(
        name="Acme", provider="greenhouse", slug=f"acme-{slug}", source="user", watched=True,
    )).inserted_primary_key[0])
    jid = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    pid = int(insert_posting(conn,
        company_id=cid, job_id=jid, provider_posting_id=slug, title="Eng",
        normalized_title="eng", first_seen_at=NOW, last_seen_at=NOW, status="open",
        consecutive_missing=0, content_hash=slug, body_text="b",
    ))
    vid = int(conn.execute(insert(posting_versions).values(
        posting_id=pid, content_hash=slug, body_text="b", captured_at=NOW,
        run_id=None, capture_reason="new",
    )).inserted_primary_key[0])
    return pid, vid


def _seed(conn, slug: str, *rows: tuple[str, str, str]) -> tuple[int, int]:
    """Seed one evaluation from (rule_id, requiredness, disposition) triples."""
    pid, vid = _version(conn, slug)
    record_evaluation(
        conn, posting_version_id=vid, profile_hash=PROFILE,
        profile_snapshot={}, rules_hash=RULES, rules_snapshot={},
        input_fingerprint=f"fp-{slug}", engine_kind="deterministic", engine_version=engine_version(),
        verdict="uncertain", score=None,
        requirements=[
            RequirementItem(
                requiredness=requiredness, requirement_text="text", jd_locator={"span": [0, 1]},
                disposition=disposition, rule_id=rule_id, support=[],
            )
            for rule_id, requiredness, disposition in rows
        ],
    )
    return pid, vid


def _flags(engine: Engine, vids: list[int], *, profile: str = PROFILE, rules: str = RULES):
    with engine.connect() as conn:
        return current_requirement_flags(conn, vids, profile, rules)


def test_an_unconfirmed_required_experience_bar_sets_only_the_experience_flag(
    engine: Engine,
) -> None:
    with engine.begin() as conn:
        pid, vid = _seed(conn, "a", ("experience_years:total_years_minimum", "required", "unmet"))
    flags = _flags(engine, [vid])
    assert flags[pid].experience_unconfirmed is True
    assert flags[pid].eligibility_unconfirmed is False


def test_an_abstained_required_hard_rule_sets_only_the_eligibility_flag(engine: Engine) -> None:
    with engine.begin() as conn:
        pid, vid = _seed(conn, "b", ("work_auth:us_authorization_required", "required", "unknown"))
    flags = _flags(engine, [vid])
    assert flags[pid].eligibility_unconfirmed is True
    assert flags[pid].experience_unconfirmed is False


def test_clearance_is_a_hard_family_too(engine: Engine) -> None:
    with engine.begin() as conn:
        pid, vid = _seed(conn, "c", ("clearance:clearance_required", "required", "unknown"))
    assert _flags(engine, [vid])[pid].eligibility_unconfirmed is True


def test_an_experience_bar_ABSTAINING_also_counts(engine: Engine) -> None:
    """`unknown` is the commonest experience outcome on a real body (`scoped_years_minimum`)."""
    with engine.begin() as conn:
        pid, vid = _seed(conn, "d", ("experience_years:scoped_years_minimum", "required", "unknown"))
    assert _flags(engine, [vid])[pid].experience_unconfirmed is True


def test_an_UNMET_hard_rule_does_NOT_set_the_eligibility_flag(engine: Engine) -> None:
    """It makes the verdict `ineligible`, which has its own drain. Counting it here would
    relabel that lead's hold as an abstain — the exact fold this catalog refuses."""
    with engine.begin() as conn:
        pid, vid = _seed(conn, "e", ("work_auth:us_authorization_required", "required", "unmet"))
    # Absent, not present-and-False: the row sets no flag, so it creates no entry at all.
    assert pid not in _flags(engine, [vid])


def test_a_NON_required_row_sets_NOTHING(engine: Engine) -> None:
    """`engine.blocking` counts only `required` rows, so a `preferred`/`bonus` bar can never make
    a verdict `ineligible` or `uncertain`. Holding a lead for one would be a hold on a
    requirement that cannot decide anything — 2,790 such rows on the live store when this was
    written, `clearance_preferred` the bulk of them."""
    with engine.begin() as conn:
        pid, vid = _seed(
            conn, "f",
            ("experience_years:total_years_minimum", "preferred", "unmet"),
            ("clearance:clearance_preferred", "preferred", "unknown"),
            ("work_auth:us_authorization_required", "bonus", "unknown"),
        )
    assert pid not in _flags(engine, [vid])


def test_a_fully_met_evaluation_sets_nothing(engine: Engine) -> None:
    with engine.begin() as conn:
        pid, vid = _seed(conn, "g", ("work_auth:us_authorization_required", "required", "met"))
    assert pid not in _flags(engine, [vid])


def test_flags_are_keyed_to_the_RIGHT_posting(engine: Engine) -> None:
    """Two postings with DIFFERENT flags, read in one call. A read that mixed up the
    evaluation -> version -> posting mapping would pass every single-posting test above and
    hold the wrong lead here."""
    with engine.begin() as conn:
        exp_pid, exp_vid = _seed(
            conn, "h", ("experience_years:total_years_minimum", "required", "unmet")
        )
        auth_pid, auth_vid = _seed(
            conn, "i", ("work_auth:us_authorization_required", "required", "unknown")
        )
    flags = _flags(engine, [exp_vid, auth_vid])
    assert flags[exp_pid].experience_unconfirmed is True
    assert flags[exp_pid].eligibility_unconfirmed is False
    assert flags[auth_pid].eligibility_unconfirmed is True
    assert flags[auth_pid].experience_unconfirmed is False


def test_a_DIFFERENT_identity_reads_no_flags(engine: Engine) -> None:
    """Identity scoping is what keeps the summary and the verdict beside it on one evaluation.

    It is also the silent failure mode: a mismatched hash yields `{}`, which reads as "nothing
    unconfirmed" and opens BOTH new gates for every lead at once. Pinned in both directions so
    the scoping cannot be dropped without a red test.
    """
    with engine.begin() as conn:
        pid, vid = _seed(conn, "j", ("work_auth:us_authorization_required", "required", "unknown"))
    assert _flags(engine, [vid])[pid].eligibility_unconfirmed is True
    assert _flags(engine, [vid], profile="other") == {}
    assert _flags(engine, [vid], rules="other") == {}


def test_no_versions_and_no_identity_are_both_empty(engine: Engine) -> None:
    with engine.begin() as conn:
        _seed(conn, "k", ("work_auth:us_authorization_required", "required", "unknown"))
    assert _flags(engine, []) == {}
    with engine.connect() as conn:
        assert current_requirement_flags(conn, [1], None, RULES) == {}
        assert current_requirement_flags(conn, [1], PROFILE, None) == {}


def test_an_unconfirmed_row_from_an_UNRELATED_family_creates_no_entry(engine: Engine) -> None:
    """The query admits an unconfirmed row from any family, but only two decide a lane.

    A `degree`/`internship`/`contract_not_fte` row entering the result would carry an all-False
    summary that reads exactly like the absent default — ~2,000 of them on the live store — so
    the entry itself would be the lie: it says "this posting was summarised and nothing was
    unconfirmed" when a requirement WAS unconfirmed and simply is not one this gate reads.
    """
    with engine.begin() as conn:
        pid, vid = _seed(conn, "l", ("degree:bachelors_required", "required", "unmet"))
    assert pid not in _flags(engine, [vid])


# --------------------------------------------------- the zero-row flag (A3), and its two controls


def test_an_evaluation_with_NO_requirement_row_sets_the_zero_row_flag(engine: Engine) -> None:
    """The 521-lead population: the catalog found nothing in the body, so nothing was cleared.

    This is the ONLY entry `current_requirement_flags` creates for a posting whose evaluation
    resolved no requirement either way, and it is what the lane's zero-row gate reads. A read that
    kept the old `disposition IN ('unmet','unknown')` filter returns `{}` here, leaves the gate
    fully open, and every literal-argument test in `test_review_gate.py` stays green.
    """
    with engine.begin() as conn:
        pid, vid = _seed(conn, "m")
    flags = _flags(engine, [vid])
    assert flags[pid].no_requirement_rows is True
    assert flags[pid].experience_unconfirmed is False
    assert flags[pid].eligibility_unconfirmed is False


def test_a_single_row_of_ANY_disposition_clears_the_zero_row_flag(engine: Engine) -> None:
    """The control, and the reason it is `met`: the flag counts ROWS, not verdicts.

    A `met` row sets neither older flag, so this posting stays ABSENT from the result — and the
    absent default (`NO_REQUIREMENT_FLAGS`) must therefore report `no_requirement_rows` False.
    Both halves matter: an implementation that entered every summarised posting would return a
    present-and-all-False entry here (indistinguishable from the default, so no test could tell),
    while one that counted only unconfirmed rows would report this lead as zero-row and hold a
    lead whose requirement the engine had DECIDED.
    """
    with engine.begin() as conn:
        pid, vid = _seed(conn, "n", ("work_auth:us_authorization_required", "required", "met"))
    assert pid not in _flags(engine, [vid])
    assert NO_REQUIREMENT_FLAGS.no_requirement_rows is False


def test_a_NON_required_row_also_clears_the_zero_row_flag(engine: Engine) -> None:
    """Requiredness is not part of THIS question, though it is part of the other two.

    A `preferred` bar can never block a verdict, so it sets neither unconfirmed flag — but the
    catalog did read the JD and produce a row, so the lead is not a clear by silence. Folding the
    zero-row test into the existing `requiredness == 'required'` filter would hold it anyway.
    """
    with engine.begin() as conn:
        pid, vid = _seed(
            conn, "o", ("experience_years:total_years_minimum", "preferred", "unmet")
        )
    assert pid not in _flags(engine, [vid])


def test_the_zero_row_flag_excludes_the_two_unconfirmed_flags(engine: Engine) -> None:
    """Mutual exclusion, from ONE query: a zero-row evaluation cannot carry an unconfirmed row.

    This is what makes the lane's ranking between them unreachable in production, and it has to be
    asserted here rather than assumed in the classifier, which takes the three booleans literally.
    """
    with engine.begin() as conn:
        empty_pid, empty_vid = _seed(conn, "p")
        held_pid, held_vid = _seed(
            conn, "q", ("work_auth:us_authorization_required", "required", "unknown")
        )
    flags = _flags(engine, [empty_vid, held_vid])
    assert flags[empty_pid] == (False, False, True, None)
    assert flags[held_pid].no_requirement_rows is False
    assert flags[held_pid].eligibility_unconfirmed is True


def test_a_posting_with_NO_evaluation_is_absent_rather_than_zero_row(engine: Engine) -> None:
    """The THIRD case, and it is not this read's to answer.

    A posting nothing evaluated under the live identity is absent from `current_verdicts` and must
    stay absent here, so the two reads keep describing the same evaluation. The lane routes it on
    the `None` verdict that arrives from the same read — never on a flag default, which would make
    an absence indistinguishable from a measured False. 34 of the 646 apply-lane leads measured on
    2026-09-03 were in this case.
    """
    with engine.begin() as conn:
        pid, vid = _version(conn, "r")
    assert _flags(engine, [vid]) == {}
    assert pid not in _flags(engine, [vid])


# --------------------------------------------------------- years_asked, from REAL engine output


def _evaluate_real(
    conn, slug: str, body: str, *, years: int = 1
) -> tuple[int, int, str, str]:
    """Seed one posting and write its evaluation through the REAL engine.

    The rationale and requirement_text are produced by `evaluate`, never written by hand, so a
    change in the engine's wording has to fail these tests rather than keep matching a pinned
    string.
    """
    pid, vid = _version(conn, slug)
    config_dir = load_settings().config_dir
    catalog = load_rules(config_dir)
    facts = as_engine_reads(Facts(total_years_experience=years), config_dir)
    policy = Policy()
    result = evaluate(body, facts, policy, catalog)
    identity = build_identity(
        posting_version_id=vid,
        facts=facts,
        policy=policy,
        catalog=catalog,
        declared_fields=declared_fields(),
    )
    write_evaluation(conn, posting_version_id=vid, identity=identity, result=result)
    return pid, vid, identity.profile_hash, identity.rules_hash


def test_years_asked_reads_the_one_total_bar_from_the_real_engine(engine: Engine) -> None:
    body = "At least 10 years of total experience required."
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-total", body)
    summary = _flags(engine, [vid], profile=profile, rules=rules)[pid]
    assert summary.years_asked == 10
    assert (
        summary.experience_unconfirmed,
        summary.eligibility_unconfirmed,
        summary.no_requirement_rows,
    ) == (True, False, False)


def test_years_asked_takes_the_larger_of_two_bars(engine: Engine) -> None:
    body = (
        "At least 6 years of total experience required. "
        "At least 10 years of total experience required."
    )
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-two", body)
    summary = _flags(engine, [vid], profile=profile, rules=rules)[pid]
    assert summary.years_asked == 10
    assert (
        summary.experience_unconfirmed,
        summary.eligibility_unconfirmed,
        summary.no_requirement_rows,
    ) == (True, False, False)


def test_years_asked_reads_a_bar_scoped_to_a_skill(engine: Engine) -> None:
    body = "At least 6 years of Python experience required."
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-scoped", body)
    summary = _flags(engine, [vid], profile=profile, rules=rules)[pid]
    assert summary.years_asked == 6
    assert (
        summary.experience_unconfirmed,
        summary.eligibility_unconfirmed,
        summary.no_requirement_rows,
    ) == (True, False, False)


def test_years_asked_is_None_for_a_preferred_only_bar(engine: Engine) -> None:
    body = "At least 10 years of total experience is preferred."
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-pref", body)
    flags = _flags(engine, [vid], profile=profile, rules=rules)
    assert pid not in flags
    default = flags.get(pid, NO_REQUIREMENT_FLAGS)
    assert default.years_asked is None
    assert (
        default.experience_unconfirmed,
        default.eligibility_unconfirmed,
        default.no_requirement_rows,
    ) == (False, False, False)


def test_years_asked_is_None_for_a_met_bar(engine: Engine) -> None:
    body = "At least 4 years of total experience required."
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-met", body, years=10)
    flags = _flags(engine, [vid], profile=profile, rules=rules)
    assert pid not in flags
    default = flags.get(pid, NO_REQUIREMENT_FLAGS)
    assert default.years_asked is None
    assert (
        default.experience_unconfirmed,
        default.eligibility_unconfirmed,
        default.no_requirement_rows,
    ) == (False, False, False)


def test_years_asked_is_None_for_a_months_bar(engine: Engine) -> None:
    body = "At least 48 months of total experience required."
    with engine.begin() as conn:
        pid, vid, profile, rules = _evaluate_real(conn, "y-months", body)
    summary = _flags(engine, [vid], profile=profile, rules=rules)[pid]
    assert summary.years_asked is None
    assert (
        summary.experience_unconfirmed,
        summary.eligibility_unconfirmed,
        summary.no_requirement_rows,
    ) == (True, False, False)


def test_years_asked_is_None_when_there_is_no_experience_row(engine: Engine) -> None:
    auth_body = "Applicants must be authorized to work in the United States."
    silent_body = "We build lovely software."
    with engine.begin() as conn:
        auth_pid, auth_vid, profile, rules = _evaluate_real(conn, "y-auth", auth_body)
        silent_pid, silent_vid, profile2, rules2 = _evaluate_real(conn, "y-none", silent_body)
    auth = _flags(engine, [auth_vid], profile=profile, rules=rules)[auth_pid]
    assert auth.years_asked is None
    assert (
        auth.experience_unconfirmed,
        auth.eligibility_unconfirmed,
        auth.no_requirement_rows,
    ) == (False, True, False)
    silent = _flags(engine, [silent_vid], profile=profile2, rules=rules2)[silent_pid]
    assert silent.years_asked is None
    assert (
        silent.experience_unconfirmed,
        silent.eligibility_unconfirmed,
        silent.no_requirement_rows,
    ) == (False, False, True)


# ----------------------------------------------------------------- the counts beside a list row


def test_check_counts_hold_every_row_and_keep_not_read_apart_from_none(engine: Engine) -> None:
    with engine.begin() as conn:
        mixed, mixed_vid = _seed(
            conn, "counts-mixed",
            ("degree:any_degree_required", "required", "met"),
            ("experience_years:total_years_minimum", "preferred", "unmet"),
            ("work_auth:us_authorization_required", "required", "unknown"),
        )
        clean, clean_vid = _seed(
            conn, "counts-clean", ("degree:any_degree_required", "required", "met")
        )
        none, none_vid = _seed(conn, "counts-none")
        _, unread_vid = _version(conn, "counts-unread")
    with engine.connect() as conn:
        counts = current_check_counts(
            conn, [mixed_vid, clean_vid, none_vid, unread_vid], PROFILE, RULES
        )
        assert counts == {mixed: (1, 2), clean: (1, 0), none: (0, 0)}
        assert current_check_counts(conn, [mixed_vid], "other", RULES) == {}
