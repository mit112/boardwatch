"""T433: three small readings, each from real postings, each with a control that must still reject.

Expected values come from reading the sentence, not from running the code. Profile P is the heading
suite's (one year of experience, every family a blocker).
"""

from __future__ import annotations

import pytest

from boardwatch.eligibility.catalog import load_rules
from tests.unit.test_eligibility_heading_context import ALL_BLOCKERS, P_FACTS, _run

BAR = "5+ years of professional experience building backend services."
REQ = [["experience_years:scoped_years_minimum", "required", "unmet"]]
PREF = [["experience_years:scoped_years_preferred", "preferred", "unmet"]]
DOMAIN = [["experience_years:domain_years_minimum", "required", "unmet"]]

CASES = [
    # --- Preferred-type headings the reader did not know ---
    ("a sentence-case Preferred background heading (Databento 740310)", f"Preferred background\n{BAR}", "eligible", PREF),
    ("the bold, bulleted form (Databento 1488274)", f"**Preferred background**\n\n* {BAR}", "eligible", PREF),
    ("a sentence-case Desired background heading", f"Desired background\n- {BAR}", "eligible", PREF),
    ("an upper-case word and a Skill Sets noun", f"DESIRED Skill Sets:\n- {BAR}", "eligible", PREF),
    ("a one-word Desired Skillset", f"Desired Skillset\n- {BAR}", "eligible", PREF),
    ("a Preferred Skill Sets heading (3 postings)", f"Preferred Skill Sets\n- {BAR}", "eligible", PREF),
    # CONTROLS: these stay bars.
    # Sentence-case Desired skills / Preferred experience are NOT built: a preference heading reaches past a
    # later binding heading the reader does not know, and Type One Energy 1356193 lost its 5-year bar that way.
    ("a sentence-case Desired skills heading is left alone", f"Desired skills\n- {BAR}", "ineligible", REQ),
    (
        "a bold What you'll need heading after Desired skills keeps its bar (Type One Energy 1356193)",
        f"**Desired skills**\n\n* Strong communication.\n\n**What you\u2019ll need:**\n\n* {BAR}",
        "ineligible", REQ,
    ),
    ("a Required background heading is a bar", f"Required background\n{BAR}", "ineligible", REQ),
    ("a longer sentence-case heading is still content (H104)", f"Preferred skills and experience\n- {BAR}", "ineligible", REQ),
    ("What We Value is ambiguous across employers and is left alone", f"What We Value\n- {BAR}", "ineligible", REQ),
    (
        "a background that might look something like this reads as Ideal candidate does (OpenAI, 37 postings)",
        "Your background might look something like:\n9+ years of professional engineering experience, excluding internships, in backend, platform, or product engineering roles.",
        "ineligible", REQ,
    ),
    ("an Ideal candidate heading still reads as requirements", f"Ideal candidate\n- {BAR}", "ineligible", REQ),
    (
        "a required heading after the new one ends it",
        f"Preferred background\nExperience with Go.\nRequired Qualifications:\n- {BAR}",
        "ineligible", REQ,
    ),
    (
        "What you\u2019ll need ends the list under Preferred background",
        "Preferred background\n- Strong communication.\n\n**What you\u2019ll need:**\n\n- {BAR}".replace("{BAR}", BAR),
        "ineligible", REQ,
    ),
    (
        "What you'll need ends the list under Desired Skill Sets",
        "Desired Skill Sets\n- Strong communication.\n\n**What you'll need:**\n\n- {BAR}".replace("{BAR}", BAR),
        "ineligible", REQ,
    ),
    (
        "What you will need to succeed ends the list under Preferred Qualifications",
        "Preferred Qualifications\n- Strong communication.\n\n**What you will need to succeed:**\n\n- {BAR}".replace("{BAR}", BAR),
        "ineligible", REQ,
    ),
    (
        "Required skills ends the list under Preferred Qualifications",
        "Preferred Qualifications\n- Strong communication.\n\n**Required skills:**\n\n- {BAR}".replace("{BAR}", BAR),
        "ineligible", REQ,
    ),
    (
        "Required skills and experience ends the list under Preferred background",
        "Preferred background\n- Strong communication.\n\n**Required skills and experience:**\n\n- 5+ years of professional experience building backend services.",
        "ineligible", REQ,
    ),
    (
        "What you will need to be successful ends the list under Preferred background",
        "Preferred background\n- Strong communication.\n\n**What you will need to be successful:**\n\n- 5+ years of professional experience building backend services.",
        "ineligible", REQ,
    ),
    (
        "Mandatory skills/experience ends the list under Preferred Qualifications",
        "Preferred Qualifications\n- Strong communication.\n\n**Mandatory skills/experience:**\n\n- 5+ years of professional experience building backend services.",
        "ineligible", REQ,
    ),
    ("a Preferred background sentence is no heading", f"Preferred background in finance. {BAR}", "ineligible", REQ),
    # --- A benefit scale is no experience bar ---
    (
        "401(k) contribution that increases after 3 years of service (Bain 223846)",
        "4.5% 401(k) company contribution, which increases after 3 years of service and is 100% vested upon start date",
        "uncertain", [],
    ),
    (
        "sabbatical after 4 years of service (Binti 785329)",
        "4 weeks of sabbatical after 4 years of service at the company",
        "uncertain", [],
    ),
    (
        "PTO that increases at 3 years of service (rithum 1493636)",
        "7 paid sick days, 2 Wellness days; at 3 years of service PTO increases to 22 days",
        "uncertain", [],
    ),
    (
        "a vacation scale by years of service (Amentum 1024949)",
        "Paid vacation. Annual allotment: 80 hours for 0-5 years of service, 120 hours for 5-10 years of service, 160 hours for 10+ years of service.",
        "uncertain", [],
    ),
    (
        "parental leave that grows with years of service (EA Risk 390739)",
        "Paid parental leave: Up to 6 weeks paid, increasing to 8 weeks with 3+ years of service, including birth, adoption, and foster placement.",
        "uncertain", [],
    ),
    # CONTROLS: a real bar worded with the same nouns still rejects.
    ("with years of service desk support", "Requirements:\n- Candidates with 5+ years of service desk support are required.", "ineligible", DOMAIN),
    ("applicants with years of service at the agency", "Only applicants with 5 years of service at the agency may apply.", "ineligible", DOMAIN),
    ("5 years of service in a related position (NVIDIA 436226)", "Minimum of 5 years of service in a related hardware/software position.", "ineligible", DOMAIN),
    ("years of service as a technician", "Qualifications:\n- 5 years of service as a field technician.", "ineligible", DOMAIN),
    ("a bar before a benefit sentence keeps its row", "Requirements: 5+ years of experience in audit.\nVacation increases after 3 years of service.", "ineligible", REQ),
]


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    return load_rules(tmp_path_factory.mktemp("no-override"))


@pytest.mark.parametrize(("label", "body", "verdict", "rows"), CASES, ids=[c[0] for c in CASES])
def test_t433_reading(catalog, label, body, verdict, rows) -> None:
    assert _run(catalog, body, P_FACTS, ALL_BLOCKERS) == (verdict, sorted(rows))
