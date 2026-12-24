"""Recall gaps found by re-measuring the LIVE apply lane on 2026-08-30, second pass.

Every span below was copied out of a posting that was sitting in the apply queue, where the
candidate could "instantly spot something that makes it ineligible" — the acceptance test this
whole sprint is against. All six patterns are DETECTION fixes: the resolver was never the
problem. `Must be a US citizen.` already decides `unmet` for `ead_or_similar` under D-322, and
`obtainable: false` already decides a clearable requirement. The engine simply produced NO ROW,
and a routing change cannot move a requirement that was never detected.

Diagnosis came BEFORE any pattern here was written, which is the F64 lesson: ten controls and
three findings once "covered" the sponsorship idiom while none of them declared the fact that
made the leak visible, so none could see it. The cause was forked four ways per the keystone
invariant — no row / abstain on a missing profile field / decided-but-unquoted / decided-but-
regrouped — and measured to be the FIRST in every one of the 26 citizenship cases.

The negative half of this file is not decoration. Widening any of these families pushes toward
MORE `ineligible`, which is the direction that silently deletes a real job, so each pattern is
pinned against the span that most nearly looks like the one it must catch.
"""

from __future__ import annotations

import pytest

from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import ClearanceFact, Facts, Policy, WorkAuthFact

BLOCKER_ALL = Policy(
    families={
        f: "blocker"
        for f in ("work_auth", "clearance", "experience_years", "internship",
                  "contract_not_fte", "degree")
    }
)
#: Mit's real resolved facts, which is what makes these decisions rather than abstains.
EAD = Facts(
    work_authorization=WorkAuthFact(status="ead_or_similar", jurisdiction="us",
                                    needs_sponsorship=True),
    security_clearance=ClearanceFact(level="none", state="none", obtainable=False),
    total_years_experience=1,
)
#: THE MULTI-TENANCY GUARD. A pattern that cannot clear anyone is a blanket veto wearing a
#: rule's name, so every citizenship span must read `met` for a citizen and every clearance
#: span must clear someone who can actually be cleared.
CITIZEN = Facts(
    work_authorization=WorkAuthFact(status="citizen", jurisdiction="us",
                                    needs_sponsorship=False),
    security_clearance=ClearanceFact(level="none", state="none", obtainable=True),
    total_years_experience=1,
)


@pytest.fixture()
def catalog(tmp_path_factory: pytest.TempPathFactory) -> RulesCatalog:
    return load_rules(tmp_path_factory.mktemp("no-override"))


def _rules(catalog: RulesCatalog, body: str, facts: Facts, family: str) -> set[str]:
    return {
        (r.rule_id or "").split(":")[-1]
        for r in evaluate(body, facts, BLOCKER_ALL, catalog).requirements
        if (r.rule_id or "").startswith(f"{family}:")
    }


def _verdict(catalog: RulesCatalog, body: str, facts: Facts) -> str:
    return evaluate(body, facts, BLOCKER_ALL, catalog).verdict


# --------------------------------------------------------------------------------------
# work_auth — 26 apply-lane postings, four structurally distinct misses
# --------------------------------------------------------------------------------------

#: (span, the pattern that must claim it). The SpaceX clause accounts for 19 of the 26 on its
#: own; the roman-numeral enumerator is why the shared 0-3 word gap could never reach the noun,
#: because `\w+` does not cross a parenthesis.
CITIZENSHIP_SPANS = [
    (
        "To conform to U.S. Government export regulations, applicant must be a (i) U.S. "
        "citizen or national, (ii) U.S. lawful, permanent resident (aka green card holder), "
        "(iii) Refugee under 8 U.S.C. 1157.",
        "us_person_export_control_required",
    ),
    (
        "Experience in Object-Oriented design and multi-threaded programming. US Citizen. "
        "Applicant selected will be subject to a government security investigation.",
        "us_citizen_standalone_required",
    ),
    (
        "Basic Qualifications. US Citizenship with an active Secret clearance or higher.",
        "us_citizen_standalone_required",
    ),
    (
        "All work must be performed within the United States by individuals authorized to "
        "work in the U.S. and who are U.S. citizens.",
        "us_citizen_predicate_required",
    ),
    (
        "The contract mandates all personnel working on the contracts be United States "
        "citizens (naturalized or native).",
        "us_citizen_predicate_required",
    ),
]


@pytest.mark.parametrize(("body", "rule"), CITIZENSHIP_SPANS)
def test_citizenship_span_is_detected_and_decided(catalog: RulesCatalog, body: str,
                                                  rule: str) -> None:
    """Detection AND decision: a row that abstains would leave the lead in the apply lane."""
    assert rule in _rules(catalog, body, EAD, "work_auth")
    assert _verdict(catalog, body, EAD) == "ineligible"


@pytest.mark.parametrize(("body", "rule"), CITIZENSHIP_SPANS)
def test_citizenship_span_clears_a_citizen(catalog: RulesCatalog, body: str,
                                           rule: str) -> None:
    assert _verdict(catalog, body, CITIZEN) != "ineligible"


#: `U.S. Citizenship and Immigration Services` is the E-Verify boilerplate. It appears in a
#: large share of US postings, names no requirement whatsoever, and was matched by the first,
#: unanchored draft of `us_citizen_standalone_required`. It is the reason that pattern anchors
#: at the start of its sentence rather than searching anywhere inside it.
CITIZENSHIP_NON_REQUIREMENTS = [
    "E-Verify is an Internet-based employment eligibility verification system operated by the "
    "U.S. Citizenship and Immigration Services.",
    "Petitions are filed with U.S. Citizenship and Immigration Services on the employee's "
    "behalf.",
    "US citizenship is preferred but not required.",
    "We do not discriminate on the basis of citizenship status, race, or national origin.",
    "Our workforce includes US citizens, permanent residents, and visa holders from 30 "
    "countries.",
    "To conform to export regulations, our shipping team must label each package correctly.",
]


@pytest.mark.parametrize("body", CITIZENSHIP_NON_REQUIREMENTS)
def test_citizenship_non_requirement_fires_nothing(catalog: RulesCatalog, body: str) -> None:
    assert _rules(catalog, body, EAD, "work_auth") == set()
    assert _verdict(catalog, body, EAD) != "ineligible"


# --------------------------------------------------------------------------------------
# T518 — `only` states the bar from behind, and "no dual citizenship" is no negation of it
# --------------------------------------------------------------------------------------

#: A permanent resident and an EAD holder who needs no sponsor. With EAD and CITIZEN they tell the
#: three bars apart: citizen only, citizen or permanent resident, US person.
LPR = EAD.model_copy(update={"work_authorization": WorkAuthFact(
    status="permanent_resident", jurisdiction="us", needs_sponsorship=False)})
EAD_NO_SPONSOR = EAD.model_copy(update={"work_authorization": WorkAuthFact(
    status="ead_or_similar", jurisdiction="us", needs_sponsorship=False)})

CITIZEN_ONLY, CITIZEN_OR_LPR, US_PERSON = "citizen", "citizen or permanent resident", "US person"
#: (person, disposition) for each bar, from what the words admit and not from the catalog.
ADMITS = {
    CITIZEN_ONLY: {"unmet": [EAD, EAD_NO_SPONSOR, LPR], "met": [CITIZEN], "unknown": []},
    CITIZEN_OR_LPR: {"unmet": [EAD, EAD_NO_SPONSOR], "met": [CITIZEN, LPR], "unknown": []},
    # An EAD holder who needs no sponsor may be a refugee or asylee, who is a US person.
    US_PERSON: {"unmet": [EAD], "met": [CITIZEN, LPR], "unknown": [EAD_NO_SPONSOR]},
}

#: Lines of open ads, labelled by hand from their own words. Each wrote no row on 2026-12-24.
ONLY_LINES = [
    ("Eligibility Requirements:\nUS Citizens only (no dual citizenship)\nAbility to obtain a secret"
     " clearance", CITIZEN_ONLY),
    ("Clearance required: US Citizens Only & Must have an Active Secret or higher clearance.",
     CITIZEN_ONLY),
    ("Clearance: US Citizens Only; must have an active Secret or higher clearance.", CITIZEN_ONLY),
    ("U.S. Citizens only for Federal Clearance Requirement.", CITIZEN_ONLY),
    ("VISA :US Citizen Only", CITIZEN_ONLY),
    ("Visa Status: US Citizens Only", CITIZEN_ONLY),
    ("The incumbent has to be a US citizen only", CITIZEN_ONLY),
    ("Location: Remote ( EST Candidate & US Citizen only)", CITIZEN_ONLY),
    ("Citizenship Requirement: U.S. Citizens Only; must be eligible to obtain a clearance.",
     CITIZEN_ONLY),
    ("National Security Compliance: Strictly US Citizens only (dual citizenship is not permitted due"
     " to NOFORN/CUI requirements).", CITIZEN_ONLY),
    ("*Visa sponsorship not available, US Citizens only.", CITIZEN_ONLY),
    ("Preferred Skills:\nU.S. Citizens only for Federal Clearance Requirement.", CITIZEN_ONLY),
    ("Who can take it: US citizens only, as the employer states.", CITIZEN_ONLY),
    ("GC or US citizen only", CITIZEN_OR_LPR),
    ("Green Card Holders or US Citizen only.", CITIZEN_OR_LPR),
    ("Client is looking for GC & US Citizen ONLY.", CITIZEN_OR_LPR),
    ("Green card holders/ US Citizens Only", CITIZEN_OR_LPR),
    ("Visa- US Citizen only & Green card only !", CITIZEN_OR_LPR),
    ("US Citizens & Green Card Holders Only", CITIZEN_OR_LPR),
    ("Visa: US Citizen/ GC only", CITIZEN_OR_LPR),
    ("U.S. citizens or lawful permanent residents only.", CITIZEN_OR_LPR),
    ("US citizens, permanent residents, and green card holders only.", CITIZEN_OR_LPR),
    ("US Persons only.", US_PERSON),
    ("ITAR eligible US persons only.", US_PERSON),
    ("US Persons Only (US citizens, lawful permanent residents, refugee or asylee).", US_PERSON),
    ("Who can take it: a US person (a US citizen or national, a green card holder, or someone with "
     "refugee status or asylum), or someone the employer can get an export license for.", US_PERSON),
]

#: The `no` or `not` belongs to the second citizenship and leaves the first one required.
DUAL_LINES = [
    "US Citizen (no dual citizenship)",
    "US Citizen (dual citizenship is not allowed).",
    "U.S. Citizenship required (no dual citizenship)",
    "U.S. citizenship only (dual citizenship not permitted) is required, as access is restricted.",
    "Must be a U.S. Citizen (No Dual Citizenship)",
    "Must be a U.S. citizen who is not a dual citizen of any other country.",
    "Must be a U.S. citizen (U.S. born or naturalized) who does not hold dual citizenship.",
    "This position requires U.S. citizenship (without dual citizenship).",
]


def _dispositions(catalog: RulesCatalog, body: str, facts: Facts) -> set[str]:
    return {
        r.disposition
        for r in evaluate(body, facts, BLOCKER_ALL, catalog).requirements
        if (r.rule_id or "").startswith("work_auth:us_")
    }


@pytest.mark.parametrize(
    ("body", "bar"), ONLY_LINES + [(line, CITIZEN_ONLY) for line in DUAL_LINES]
)
def test_each_person_reads_the_bar_the_line_states(
    catalog: RulesCatalog, body: str, bar: str
) -> None:
    for disposition, people in ADMITS[bar].items():
        for person in people:
            assert _dispositions(catalog, body, person) == {disposition}, person.work_authorization


#: The first two are one employer's sentence on 94 open ads, about bars its OTHER postings state.
ONLY_NON_REQUIREMENTS = [
    "Stricter U.S. Citizen ONLY requirements (needed for some Engineering or R&D roles) will be "
    "included in the Required Qualifications section of the posted position.",
    "Stricter U.S. Citizen ONLY\nrequirements (needed for some Engineering or R&D roles) will be "
    "included in the Required Qualifications section of the posted position.",
    "This role is not limited to US citizens only.",
    "Non-US citizens only: attach a copy of your visa.",
    "Non-U.S. persons only: complete form W-8BEN.",
    "This role may require work with U.S. persons only, and may be restricted to the United States.",
    "US citizenship is not required (no dual citizenship restrictions apply).",
    "U.S. citizens only requirements apply to some of our other openings.",
    "US CITIZENS, GREEN CARD AND EAD GREEN CARD HOLDERS ONLY",
]


@pytest.mark.parametrize("body", ONLY_NON_REQUIREMENTS)
def test_an_only_line_that_states_no_bar_fires_nothing(catalog: RulesCatalog, body: str) -> None:
    assert _rules(catalog, body, EAD, "work_auth") == set()


#: A bar for some openings, or one that lets a third status in as well. A citizen passes each; whether
#: anybody else does is not for the line to decide.
UNDECIDED_ONLY_LINES = [
    "Some positions are for US citizens only.",
    "Some roles are open to US persons only.",
    "EAD, GC or US citizens only",
    "GC/EAD/US Citizen only",
    "H1B, Green Card or US Citizens only",
    "H4 EAD or US Citizens only",
    "TN visa or US citizens only",
    "Work authorization: OPT/CPT, GC, US Citizen only",
    "Asylees, refugees or US citizens only",
    # The `no` refuses C2C and nobody's status.
    "No C2C, EAD, GC or US citizens only",
    "Candidates must be on W2 (no C2C), EAD, GC or US citizens only",
    "Unable to sponsor H1B; EAD, GC or US citizens only",
    # Shorthand no list grammar holds.
    "L2S, GC, US Citizens only",
    "EAD (H4/L2), GC or US Citizens only",
    "EAD holders with valid work permit, GC or US citizens only",
    "EAD/GC/USC or US Citizen only",
]


@pytest.mark.parametrize("body", UNDECIDED_ONLY_LINES)
def test_an_only_bar_that_may_admit_others_is_undecided(catalog: RulesCatalog, body: str) -> None:
    assert _dispositions(catalog, body, EAD) == {"unknown"}
    assert _dispositions(catalog, body, CITIZEN) == {"met"}


#: A green card in a form the wider bar does not read. Its holder may pass, so the line rejects none.
GREEN_CARD_BESIDE_LINES = [
    "Green Card (GC) or US Citizen only",
    "Permanent Resident (Green Card) or US Citizens only",
    "Lawful Permanent Residents (LPR) or US Citizens only",
    "GC's or US Citizens only",
    "Green Card holders as well as US citizens only",
    "US Citizens only (Green Card holders also accepted)",
    "US Citizens only; Green Card holders are welcome too.",
]


@pytest.mark.parametrize("body", GREEN_CARD_BESIDE_LINES)
def test_a_green_card_beside_the_bar_rejects_no_permanent_resident(
    catalog: RulesCatalog, body: str
) -> None:
    assert _dispositions(catalog, body, LPR) == {"unknown"}
    assert _dispositions(catalog, body, CITIZEN) == {"met"}


#: A status the line refuses, a state and a support level: none of them lets anybody else in.
NOT_ADMITTED_LINES = [
    "No H1B or OPT, US citizens only",
    "No C2C/H1B, US Citizens only",
    "No GC or EAD, US Citizens only",
    "We do not sponsor H1B visas or OPT, US Citizens only",
    "We can't sponsor H1B, US citizens only.",
    "Location: Nashville, TN, US Citizens only",
    "L2 support engineer, US Citizens only",
]


@pytest.mark.parametrize("body", NOT_ADMITTED_LINES)
def test_a_status_that_is_not_admitted_leaves_the_bar(catalog: RulesCatalog, body: str) -> None:
    assert "unmet" in _dispositions(catalog, body, EAD)


# --------------------------------------------------------------------------------------
# clearance — the ADJECTIVE STACK, 11 apply-lane postings
# --------------------------------------------------------------------------------------

#: The twin's object list is a single OPTIONAL group, so it admits exactly one modifier.
#: Every span here stacks two or more, or uses `eligible FOR` in place of `to obtain`.
CLEARABLE_SPANS = [
    "Eligible to obtain and maintain an active U.S. Secret security clearance.",
    "Ability to obtain and maintain a U.S. Top Secret SCI security clearance.",
    "Must be eligible to obtain and maintain a U.S. TS clearance.",
    "Must be eligible for a US DoD security clearance.",
]


@pytest.mark.parametrize("body", CLEARABLE_SPANS)
def test_clearable_stack_is_detected_and_decided(catalog: RulesCatalog, body: str) -> None:
    assert "clearable_leveled_required" in _rules(catalog, body, EAD, "clearance")
    assert _verdict(catalog, body, EAD) == "ineligible"


@pytest.mark.parametrize("body", CLEARABLE_SPANS)
def test_clearable_stack_clears_someone_who_can_be_cleared(catalog: RulesCatalog,
                                                           body: str) -> None:
    assert _verdict(catalog, body, CITIZEN) != "ineligible"


#: The twin carries NO hedge suppressor, which survives only because its reach is narrow —
#: measured across all three live lanes, zero postings hedge a phrasing it can see. This
#: sibling reaches wider, so the guard is added where the reach is added.
CLEARANCE_HEDGES = [
    "Willingness to obtain a US Secret security clearance is a plus.",
    "Ability to obtain and maintain an active U.S. Secret security clearance is preferred.",
    "Eligible for a US DoD security clearance — nice to have.",
    "Ability to obtain a U.S. Top Secret SCI security clearance is not required.",
]


@pytest.mark.parametrize("body", CLEARANCE_HEDGES)
def test_hedged_clearance_is_not_a_blocker(catalog: RulesCatalog, body: str) -> None:
    assert "clearable_leveled_required" not in _rules(catalog, body, EAD, "clearance")
    assert _verdict(catalog, body, EAD) != "ineligible"


# --------------------------------------------------------------------------------------
# experience_years — the two shapes left after the range fix
# --------------------------------------------------------------------------------------

#: SHAPE 1: a domain LIST before `experience`. The scoped tail allows a head word plus two
#: more and its word run cannot cross a comma.
DOMAIN_LIST_SPANS = [
    "4+ years of software engineering or SRE experience.",
    "5+ years of DevOps, platform engineering, or SRE experience in an enterprise environment.",
    "3+ years of professional software or data engineering experience.",
    "3+ years of software development, software systems engineering, or software validation "
    "experience with related tooling.",
]


@pytest.mark.parametrize("body", DOMAIN_LIST_SPANS)
def test_domain_list_reaches_the_experience_noun(catalog: RulesCatalog, body: str) -> None:
    """The list is read through to its `experience` noun, by the domain list or, where the scoped
    tail's `{0,3}` also reaches it, by the scoped row the domain list yields to (T234)."""
    rows = [
        r for r in evaluate(body, EAD, BLOCKER_ALL, catalog).requirements
        if (r.rule_id or "").split(":")[-1] in ("domain_list_years_minimum", "scoped_years_minimum")
    ]
    assert [body[slice(*r.jd_locator["span"])].endswith("experience") for r in rows] == [True]


#: SHAPE 2: no `experience` noun anywhere. The number and the domain carry the requirement.
DOMAIN_ONLY_SPANS = [
    "5+ years' embedded SW; strong RTOS expertise.",
    "15+ Years of Systems Engineering: proven track record of operating production systems.",
    "2 years in SaaS, PaaS, or IaaS software development.",
    "Minimum of 5 years of service in a related hardware/software position.",
    "EXPERIENCE: 3+ year web development, in-house or agency.",
]


@pytest.mark.parametrize("body", DOMAIN_ONLY_SPANS)
def test_domain_only_bar_is_detected(catalog: RulesCatalog, body: str) -> None:
    assert "domain_years_minimum" in _rules(catalog, body, EAD, "experience_years")


#: Every one of these is company-side tenure prose lifted from the measured residue, and every
#: one carries a number a candidate could never be asked for. The 2-19 bound is what keeps them
#: out; `(?<!to\s)` keeps an ABOVE bound out, which would reject the new grads this tool exists
#: to find.
EXPERIENCE_NON_REQUIREMENTS = [
    "30+ years of pioneering robotics research and 150+ professionals driving innovation.",
    "For 25 years it has been a unique legacy of innovation fuelled by great technology.",
    "For 10 years, helping more than half a million families improve their transportation.",
    "Up to 3 years web development is all we expect from a new graduate.",
]


@pytest.mark.parametrize("body", EXPERIENCE_NON_REQUIREMENTS)
def test_experience_non_requirement_fires_nothing(catalog: RulesCatalog, body: str) -> None:
    assert _rules(catalog, body, EAD, "experience_years") == set()


def test_hedged_scoped_bar_writes_only_the_preferred_carrier(catalog: RulesCatalog) -> None:
    """A hedged scoped bar is kept as a `preferred` row (T173, D-590), never a required one,
    so it can never reject anyone."""
    body = "5+ years of DevOps experience is preferred but not required."
    result = evaluate(body, EAD, BLOCKER_ALL, catalog)
    rows = [r for r in result.requirements
            if (r.rule_id or "").startswith("experience_years:")]
    assert [(r.rule_id, r.requiredness) for r in rows] == [
        ("experience_years:scoped_years_preferred", "preferred")
    ]
    assert result.verdict != "ineligible"


def test_domain_years_defers_when_the_experience_noun_is_present(catalog: RulesCatalog) -> None:
    """`domain_years_minimum` exists for spans with NO `experience` noun, and its lookahead is
    what makes that definition enforceable. Without it three rows landed on one span; the
    verdict was unchanged, but the abstain report counts ROWS, so the noise would have read as
    a real jump in experience detections."""
    body = "2+ years of industry software engineering experience."
    rules = _rules(catalog, body, EAD, "experience_years")
    assert "domain_years_minimum" not in rules
    assert "scoped_years_minimum" in rules
