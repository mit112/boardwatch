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
    asks_for_a_year,
    board_employer,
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
    title="Software Engineer, New Grad", says_entry=True, asks_for_a_year=False,
    judged="eligible", contradicted=False, age_days=3,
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


@pytest.mark.parametrize("says", [True, False])
def test_a_top_employers_job_that_asks_for_a_year_is_silver_for_its_own_reason(says: bool) -> None:
    """The owner's answer of 2026-12-26: such a job stays silver, listed first there."""
    job = replace(GOLD_JOB, title="Software Engineer I", says_entry=says, asks_for_a_year=True)
    assert _tier(job, TOP) == (Tier.SILVER, TierReason.TOP_A_YEAR)
    assert _tier(replace(job, age_days=30), TOP) == (Tier.SILVER, TierReason.TOP_A_YEAR)
    assert _tier(replace(job, age_days=31), TOP)[0] is Tier.BRONZE
    assert _tier(replace(job, judged=None), TOP)[0] is Tier.BRONZE


def test_a_year_changes_nothing_for_a_smaller_company_or_a_higher_level() -> None:
    small = replace(GOLD_JOB, title="Software Engineer I", asks_for_a_year=True)
    assert _tier(small, SMALL_SPONSOR) == (Tier.SILVER, TierReason.NEW_GRAD_SMALLER)
    higher = replace(small, title="Software Engineer 2", says_entry=False)
    assert _tier(higher, TOP) == (Tier.BRONZE, TierReason.TOP_HIGHER_LEVEL)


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


ZERO_OR_ONE = (
    "A Bachelor's degree with 0 years of work experience; or\n"
    "An apprenticeship or boot camp with 1 year of work experience"
)


@pytest.mark.parametrize(("title", "body", "entry"), [
    ("Software Engineer", "The team is looking for new graduates to join.", True),
    ("Software Engineer", "This role is for a recent graduate who likes cars.", True),
    ("Developer", "Perfect for recent graduates passionate about software", True),
    ("AI Engineer", "A role designed for a new or recent graduate.", True),
    ("Software Engineer", "Expected graduation in 2026, or graduated within the last 24 months", True),
    ("AI Engineer", "Build the future as our next Entry-Level AI Agentic Software Engineer.", True),
    ("Software Engineer", "We are seeking an early-career Full Stack Developer.", True),
    ("Software Engineer", "This role is aimed at someone early in their career.", True),
    ("Software Engineer", ZERO_OR_ONE, True),
    ("Software Engineer", "0-2+ years of experience with Java", True),
    ("Full-Stack Software Engineer (University Relations)", "", True),
    ("Emerging Talent - Software Engineer (Cloud)", "", True),
    ("Front-End Engineer \u2013 2027 (US)", "", True),
    ("Software Engineer Full Stack / Backend I (Full Time)", "", True),
    # A doctorate with no years is not a new graduate's job.
    ("Software Engineer", "A PhD and 0 years of experience", False),
    ("Software Engineer", "Whether you are an early career engineer or a veteran, apply.", False),
    ("Software Engineer", "You will mentor an early career engineer.", False),
    ("Software Engineer", "This role is not for recent graduates.", False),
    ("Software Engineer", "We run programs for new grads in our Austin office.", False),
    ("Software Engineer", "10 years of experience", False),
    ("Software Engineer II", "The team is looking for new graduates.", False),
    ("Software Engineer 2, University Relations", "", False),
    ("Software Engineering Intern 2027", "", False),
])
def test_the_tiers_know_more_words_for_a_new_grad_job(
    tmp_path: Path, title: str, body: str, entry: bool
) -> None:
    field = field_tier(load_leveling(tmp_path), "software")
    assert field is not None
    assert says_entry(title, body, field) is entry


def test_the_wider_words_release_no_job_the_judge_holds(tmp_path: Path) -> None:
    """`asks_for_entry` overrules a judge that read the job above level (T475). It stays strict."""
    field = field_tier(load_leveling(tmp_path), "software")
    assert field is not None
    for body in ("The team is looking for new graduates to join.", ZERO_OR_ONE,
                 "We are seeking an early-career Full Stack Developer."):
        assert says_entry("Software Engineer", body, field)
        assert not field.asks_for_entry("Software Engineer", body)


@pytest.mark.parametrize(("title", "body", "asks"), [
    # From the employers' own pages, read on 2026-12-26.
    ("Software Engineer I", "1\u20133 years of professional experience in software development.", True),
    ("Software Engineer I", "1+ years of industry software development experience "
                            "(internships do not count toward this)", True),
    ("Software Engineer", "Technical Experience; 1-3+ years of professional experience", True),
    ("Cloud Engineer", "1+ years of experience", True),
    ("Full Stack Software Engineer", "1\u20133 years of relevant software-development experience, "
     "including internships, co-op assignments, academic projects", False),
    ("Software Engineer", "At least 1 year of experience, including internships or co-ops", False),
    ("Software Engineer", ZERO_OR_ONE, False),
    ("Software Engineer", "Minimum of one (1) year of experience with Java", True),
    ("Software Engineer", "Bachelor's degree. 1+ years building web services", True),
    ("Software Engineer", "A master's is a plus; 1+ years full-stack development", True),
    ("Software Engineer", "1+ years of Java experience preferred", False),
    ("Software Engineer", "Desired: 1+ years of Java experience", False),
    # Words that only look like an internship or a wish.
    ("Software Engineer I", "1+ years of experience building internal tools", True),
    ("Software Engineer I", "1+ years of experience on an international team", True),
    ("Software Engineer I", "1+ years of experience and a desire to learn", True),
    ("Software Engineer I", "1+ years of experience, ideally in Java", True),
    ("Software Engineer", "This 1-year rotational program gives you experience", False),
    ("Software Engineer", "0-1 years of experience", False),
    ("Software Engineer", "Less than 1 year of experience", False),
    ("Software Engineer", "11 years of experience", False),
    ("Software Engineer", "3 years of experience", False),
    ("Software Engineer", "A one-year contract", False),
    # The title says it in so many words, and a rung does not.
    ("Software Engineer, New Grad", "1+ years of experience", False),
    ("Software Engineer I", "1+ years of experience", True),
])
def test_what_asks_for_a_year(tmp_path: Path, title: str, body: str, asks: bool) -> None:
    field = field_tier(load_leveling(tmp_path), "software")
    assert field is not None
    assert asks_for_a_year(title, body, field) is asks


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


_TOP_BARE = EmployerLists(top=frozenset({
    "welltower", "united parcel service", "lseg", "boston consulting group", "electronic arts",
    "samsung semiconductor", "t mobile", "ups", "amazon",
}))


@pytest.mark.parametrize("name", [
    # T559: a stock ticker with its exchange, a country, or the name's own initials either way round.
    "Welltower Inc. (NYSE: WELL)", "Welltower Inc. (NASDAQ:WELL)",
    "Samsung Semiconductor Inc (US)", "Amazon (USA)", "Amazon (UK)", "Amazon (India)",
    "United Parcel Service (UPS)", "LSEG (London Stock Exchange Group)",
    "Boston Consulting Group (BCG)", "Electronic Arts (EA)", "Electronic Arts Inc. (EA)",
    "UPS (United Parcel Service)",
])
def test_a_bracket_that_only_decorates_a_name_does_not_hide_a_top_employer(name: str) -> None:
    assert read_employer(name, _index(), _TOP_BARE).top


@pytest.mark.parametrize("name", [
    "T-Mobile (Wireless Vision, LLC)", "Amazon (Payments)", "Electronic Arts (XY)",
    "Welltower (Contractor: WELL)",
    # One trailing bracket only.
    "Welltower (US) (NYSE: WELL)",
])
def test_any_other_bracket_stays_part_of_the_name(name: str) -> None:
    assert not read_employer(name, _index(), _TOP_BARE).top


def test_the_name_as_written_answers_before_the_name_without_its_bracket() -> None:
    lists = EmployerLists(
        top=frozenset({"acme", "globex us"}), staffing=frozenset({"acme us", "globex"})
    )
    assert read_employer("Acme (US)", _index(), lists).staffing is True
    assert read_employer("Globex (US)", _index(), lists).top


def test_a_bracketed_name_finds_the_filings_and_the_board_of_the_bare_name() -> None:
    index = _index(**{"welltower": _record(100), "welltower us": _record(1)})
    assert read_employer("Welltower Inc. (NYSE: WELL)", index, EmployerLists()).top
    assert index.lookup("Welltower (US)") == _record(1)
    lists = EmployerLists(boards={"welltower": "ventas"})
    assert board_employer("Welltower Inc. (NYSE: WELL)", _index(), lists) == "ventas"
    assert board_employer("Initech (US)", _index(), lists) == "initech"
