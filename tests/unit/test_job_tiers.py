"""The tiers, against the owner's rule of 2026-12-26 (D-826), not against the code's own answers."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from boardwatch.rank.job_tiers import (
    CONFIG_FILENAME,
    TIER_OF,
    Employer,
    EmployerLists,
    JobFacts,
    Tier,
    TierReason,
    load_employer_lists,
    names_a_higher_level,
    read_employer,
    says_entry,
    tier_reason,
)
from boardwatch.rank.leveling import field_tier, load_leveling
from boardwatch.rank.sponsors import SponsorIndex, SponsorRecord

#: Passes all four gold conditions.
GOLD_JOB = JobFacts(
    title="Software Engineer, New Grad", says_entry=True, judged="eligible",
    contradicted=False, age_days=3,
)
TOP = Employer(top=True, staffing=False, files_visas=True)
SMALL_SPONSOR = Employer(top=False, staffing=False, files_visas=True)
NO_RECORD = Employer(top=False, staffing=None, files_visas=False)


def _tier(job: JobFacts, employer: Employer, *, needs: bool = True) -> tuple[Tier, TierReason]:
    reason = tier_reason(job, employer, needs_sponsorship=needs)
    return TIER_OF[reason], reason


def test_gold_needs_all_four() -> None:
    assert _tier(GOLD_JOB, TOP)[0] is Tier.GOLD
    for job, employer in (
        (replace(GOLD_JOB, says_entry=False), TOP),
        (GOLD_JOB, SMALL_SPONSOR),
        (replace(GOLD_JOB, judged="uncertain"), TOP),
        (replace(GOLD_JOB, judged=None), TOP),
        (replace(GOLD_JOB, contradicted=True), TOP),
        (replace(GOLD_JOB, age_days=15), TOP),
    ):
        assert _tier(job, employer)[0] is not Tier.GOLD


@pytest.mark.parametrize(("age", "tier"), [(0, Tier.GOLD), (14, Tier.GOLD), (15, Tier.SILVER),
                                           (200, Tier.SILVER)])
def test_a_gold_job_past_fourteen_days_is_silver_and_stays_there(age: int, tier: Tier) -> None:
    assert _tier(replace(GOLD_JOB, age_days=age), TOP)[0] is tier


@pytest.mark.parametrize(("age", "tier"), [(30, Tier.SILVER), (31, Tier.BRONZE)])
def test_a_top_employer_that_states_no_level_is_silver_for_thirty_days(
    age: int, tier: Tier
) -> None:
    job = replace(GOLD_JOB, title="Software Engineer", says_entry=False, age_days=age)
    assert _tier(job, TOP)[0] is tier


def test_a_title_with_a_higher_level_is_not_one_that_states_none() -> None:
    job = replace(GOLD_JOB, title="Software Developer 3", says_entry=False)
    assert _tier(job, TOP) == (Tier.BRONZE, TierReason.TOP_HIGHER_LEVEL)


def test_a_new_grad_job_at_a_smaller_company_goes_by_its_visa_record() -> None:
    assert _tier(GOLD_JOB, SMALL_SPONSOR)[0] is Tier.SILVER
    assert _tier(GOLD_JOB, NO_RECORD) == (Tier.BRONZE, TierReason.NEW_GRAD_NO_RECORD)
    # The record says nothing about a job for someone who needs no sponsor.
    assert _tier(GOLD_JOB, NO_RECORD, needs=False)[0] is Tier.SILVER


@pytest.mark.parametrize("employer", [
    Employer(top=False, staffing=True, files_visas=True),
    Employer(top=True, staffing=True, files_visas=True),
])
@pytest.mark.parametrize("job", [
    GOLD_JOB,
    replace(GOLD_JOB, judged=None),
    replace(GOLD_JOB, contradicted=True),
    replace(GOLD_JOB, says_entry=False, age_days=90),
])
def test_a_staffing_firm_is_in_no_other_tier(job: JobFacts, employer: Employer) -> None:
    assert _tier(job, employer)[0] is Tier.STAFFING


def test_a_job_the_judge_has_not_read_says_so() -> None:
    assert _tier(replace(GOLD_JOB, judged=None), TOP) == (Tier.BRONZE, TierReason.NOT_JUDGED)


def test_every_reason_has_a_tier() -> None:
    assert set(TIER_OF) == set(TierReason)
    assert set(TIER_OF.values()) == set(Tier)


@pytest.mark.parametrize("enum", [Tier, TierReason])
def test_the_page_knows_every_tier_and_reason(enum: type[Tier] | type[TierReason]) -> None:
    types = Path(__file__).parents[2] / "web" / "src" / "api" / "types.ts"
    found = re.search(rf"export type {enum.__name__} =(.*?);", types.read_text("utf-8"), re.S)
    assert found is not None
    assert set(re.findall(r'"(\w+)"', found.group(1))) == {member.value for member in enum}


@pytest.mark.parametrize(("title", "higher"), [
    ("Software Developer 3", True),
    ("Software Engineer 2 - Mobile", True),
    ("Software Engineer, Backend, Level 4", True),
    ("SDE2", True),
    ("SDE-2", True),
    ("Software Engineer-2", True),
    ("Software Engineer 2/3", True),
    ("Software Engineer L4", True),
    ("Software Engineer II", True),
    ("Software Developer III, Payments", True),
    ("Programmer Analyst IV", True),
    ("Software Engineer Level II", True),
    ("Systems Administrator 3 - Payments", True),
    ("Software Engineer - 2", True),
    ("Software Engineer, 2", True),
    ("Software Engineer (2)", True),
    ("SDE - 2", True),
    ("Backend Engineer, Payments, L4", True),
    ("Software Engineer - 4 Month Contract", False),
    ("Software Engineer 6 months", False),
    ("Software Engineer 2-year program", False),
    ("Software Engineer 3-D Rendering", False),
    ("Software Engineer IV&V", False),
    ("Network Software Engineer, L2/L3 Protocols", False),
    ("Software Engineer 1/2", False),
    ("Software Engineer I/II", False),
    ("Software Engineer I - II", False),
    ("SDE1", False),
    ("Software Engineer L1", False),
    ("Software Engineer 3D Graphics", False),
    ("Software Engineer 2027", False),
    ("Software Engineer, Virtual Reality", False),
    ("Software Engineer 1", False),
    ("Software Engineer-Level 1-Emerging Technology", False),
    ("Software Engineer I", False),
    ("Software Engineer", False),
    ("Software Development Engineer, Robotics - 2027", False),
])
def test_level_numbers_in_a_title(title: str, higher: bool) -> None:
    assert names_a_higher_level(title) is higher


@pytest.mark.parametrize(("title", "body", "entry"), [
    ("Software Engineer, New Grad", "", True),
    ("Software Engineer I", "", True),
    ("Software Engineer", "We ask for 0 to 2 years of experience.", True),
    ("Software Engineer", "We ask for 5 years of experience.", False),
    # The sentence does not speak for a title that names a higher level, and the title does.
    ("QA Engineer 2", "We ask for 0 to 2 years of experience.", False),
    ("SDE2", "We ask for 0 to 2 years of experience.", False),
    ("Software Engineer II", "We ask for 0 to 2 years of experience.", False),
    ("Software Engineer 2, New Grad", "", True),
    ("Software Engineer Intern", "We ask for 0 to 2 years of experience.", False),
    ("Graduate Intern, Software", "", False),
])
def test_what_says_a_job_takes_someone_starting_out(
    tmp_path: Path, title: str, body: str, entry: bool
) -> None:
    field = field_tier(load_leveling(tmp_path), "software")
    assert field is not None
    assert says_entry(title, body, field) is entry


def _record(computing: int, secondary: int = 0) -> SponsorRecord:
    return SponsorRecord(
        name="x", feins=(), certified_rows=computing, computing_rows=computing,
        computing_new_employment_rows=0, computing_low_wage_rows=0,
        secondary_entity_rows=secondary, naics2="54", state="CA", latest_decision=None,
    )


def _index(**records: SponsorRecord) -> SponsorIndex:
    named = {key.replace("_", " "): record for key, record in records.items()}
    return SponsorIndex(records=named, exclusions=frozenset(), problem=None)


@pytest.mark.parametrize(("filings", "top"), [(99, False), (100, True)])
def test_a_hundred_filings_make_a_top_employer(filings: int, top: bool) -> None:
    index = _index(acme_robotics=_record(filings))
    assert read_employer("Acme Robotics, Inc.", index, EmployerLists()).top is top


def test_a_staffing_firm_is_not_a_top_employer_for_its_filings() -> None:
    index = _index(acme_talent=_record(500, secondary=400))
    found = read_employer("Acme Talent", index, EmployerLists())
    assert (found.top, found.staffing) == (False, True)


def test_the_owners_lists_outrank_the_filings(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(
        'top_employers = ["Acme Talent", "AB"]\nstaffing_firms = ["Acme Robotics"]\n'
    )
    lists = load_employer_lists(tmp_path)
    index = _index(acme_talent=_record(500, secondary=400), acme_robotics=_record(500))
    listed = read_employer("Acme Talent LLC", index, lists)
    assert (listed.top, listed.staffing) == (True, False)
    # A short name is never matched in the filings; the owner's own list may hold one.
    assert read_employer("AB Inc.", index, lists).top is True
    firm = read_employer("Acme Robotics", index, lists)
    assert (firm.top, firm.staffing) == (False, True)


def test_no_file_is_no_problem(tmp_path: Path) -> None:
    assert load_employer_lists(tmp_path) == EmployerLists()


@pytest.mark.parametrize("text", [
    "top_employers = [",
    'top_employer = ["Acme"]',
    'top_employers = ["Acme Inc."]\nstaffing_firms = ["acme"]',
])
def test_an_unusable_file_is_reported_and_not_half_used(tmp_path: Path, text: str) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(text)
    lists = load_employer_lists(tmp_path)
    assert lists.problem is not None and CONFIG_FILENAME in lists.problem
    assert (lists.top, lists.staffing) == (frozenset(), frozenset())
