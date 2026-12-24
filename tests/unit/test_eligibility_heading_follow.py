"""T413 follow-ups: the shared heading classifier, the closed presentation envelope,
the mixed-heading veto and the `Education:` colon fix.

One classification per physical line (`_classify_heading_line`) is consumed by both
heading consumers -- `_on_heading_line` for reach and `_heading_reading` for the hedge
machinery -- so a heading cannot end a hedge in one place and supply one in another.
The envelope is closed (`✅`/`📌` + whitespace, `#`/`>` prefixes, one bullet, balanced
whole-label emphasis), every other kind still needs `_looks_like_header` on the inner
phrase. In heading position, `Recommended` follows the same rules as `Preferred` (D-765).

Expected rows are from the design table (§5), not from running the code: Y/S/G/A from
the brief, facts bachelor/CS/2 years, all seven families blockers. For a marked (offset)
case the stored span must quote the exact bar text at the expected occurrence.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.detect import (
    _classify_heading_line,
    _heading_reading,
    _heading_text,
    split_units,
)
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Facts, Policy

FAMILIES = ("work_auth", "experience_years", "clearance", "degree", "student_status", "contract_not_fte", "internship")
FACTS = Facts.model_validate({"highest_degree": "bachelor", "field_of_study": "computer_science", "total_years_experience": 2})
FACTS_NO_YEARS = Facts.model_validate({"highest_degree": "bachelor", "field_of_study": "computer_science"})
POLICY = Policy(families=dict.fromkeys(FAMILIES, "blocker"))

Y = "5 years of experience."
S = "5 years of experience in audit."
G = "Go experience"
L = "Ability to obtain a Secret clearance"
A = "Bachelor degree or 5 years of experience."
INTERNSHIP_BAR = "This is an internship role."
K = "This position is a contract role."
FACTS_B2628 = Facts.model_validate(
    {
        "highest_degree": "bachelor",
        "field_of_study": "computer_science",
        "total_years_experience": 2,
        "internship_preference": "exclude",
        "employment_type_preference": "fte_only",
    }
)

P = ["experience_years:total_years_preferred", "preferred", "unmet"]
PS = ["experience_years:scoped_years_preferred", "preferred", "unmet"]
R = ["experience_years:total_years_minimum", "required", "unmet"]
RS = ["experience_years:scoped_years_minimum", "required", "unmet"]
U = ["experience_years:total_years_minimum", "required", "unknown"]
PU = ["experience_years:total_years_preferred", "preferred", "unknown"]
CLR_PU = ["clearance:clearance_preferred", "preferred", "unknown"]
CLR_U1 = ["clearance:clearable_required", "required", "unknown"]
CLR_U2 = ["clearance:clearable_leveled_required", "required", "unknown"]
# T413: a listed master's under a preference heading is a wish.
MP = ["degree:master_in_field_listed_preferred", "preferred", "unmet"]
RANGE_P = ["experience_years:range_years_preferred", "preferred", "unmet"]
RANGE_R = ["experience_years:range_years_minimum", "required", "unknown"]
INTERNSHIP_R = ["internship:internship_role_declared", "required", "unmet"]
CONTRACT_R = ["contract_not_fte:contract_engagement_declared", "required", "unmet"]


@pytest.fixture(scope="module")
def catalog():  # type: ignore[no-untyped-def]
    return load_rules(Path(tempfile.mkdtemp()))


def _run(catalog, body: str, facts: Facts = FACTS):  # type: ignore[no-untyped-def]
    result = evaluate(body, facts, POLICY, catalog)
    rows = sorted([r.rule_id, r.requiredness, r.disposition] for r in result.requirements)
    return result, rows


# (label, body, verdict, rows, bar_text_for_offset_or_None)
CASES = [
    ("A01-pref", f"✅ Preferred Qualifications\n- {Y}", "eligible", [P], Y),
    ("A01-req", f"✅ Required Qualifications\n- {Y}", "ineligible", [R], Y),
    ("A02-pref", f"📌 Preferred Qualifications:\n- {S}", "eligible", [PS], None),
    ("A02-req", f"📌 Minimum Qualifications:\n- {S}", "ineligible", [RS], None),
    ("A03-pref", f"**Preferred:**\n- {Y}", "eligible", [P], Y),
    ("A03-req", f"**Required:**\n- {Y}", "ineligible", [R], Y),
    ("A04-pref", f"**Preferred**:\n- {Y}", "eligible", [P], Y),
    ("A04-req", f"**Required**:\n- {Y}", "ineligible", [R], Y),
    ("A05-pref", f"__Preferred Qualifications__\n- {Y}", "eligible", [P], None),
    ("A05-req", f"__Required Qualifications__\n- {Y}", "ineligible", [R], None),
    ("A06-pref", f"### Nice to have\n- {Y}", "eligible", [P], None),
    ("A06-req", f"### Must Have\n- {Y}", "ineligible", [R], None),
    ("A07-pref", f"- Preferred:\n- {Y}", "eligible", [P], None),
    ("A07-req", f"- Required:\n- {Y}", "ineligible", [R], None),
    ("A08-pref", f"> Preferred Skills:\n- {Y}", "eligible", [P], None),
    ("A08-req", f"> Required Skills:\n- {Y}", "ineligible", [R], None),
    ("A09-pref", f"## **Preferred Qualifications:**\n- {S}", "eligible", [PS], "5 years of experience in"),
    ("A09-req", f"## **Required Qualifications:**\n- {S}", "ineligible", [RS], "5 years of experience in"),
    ("A10-pref", f"Preferred Qualifications\n## Python\n- {Y}", "eligible", [P], None),
    ("A10-req", f"Requirements\n## Python\n- {Y}", "ineligible", [R], None),
    ("A11-pref", f"Preferred Qualifications\n> Python\n- {Y}", "eligible", [P], None),
    ("A11-req", f"Requirements\n> Python\n- {Y}", "ineligible", [R], None),
    ("A12-pref", f"Preferred Qualifications\n✅ Compensation\n✅ Payroll\n✅ {S}", "eligible", [PS], None),
    ("A12-req", f"Requirements\n✅ Compensation\n✅ Payroll\n✅ {S}", "ineligible", [RS], None),
    ("A13-pref", f"Preferred Qualifications\n- Python\n- {Y}", "eligible", [P], None),
    ("A13-req", f"Requirements\n- Python\n- {Y}", "ineligible", [R], None),
    ("A14-pref", f"Preferred Qualifications\n## Foo\n- {Y}", "eligible", [P], None),
    ("A14-req", f"Requirements\n## Foo\n- {Y}", "ineligible", [R], None),
    ("A15-pref", f"Preferred Qualifications\n## Education:\n- {Y}", "eligible", [P], None),
    ("A15-req", f"Requirements\n## Education:\n- {Y}", "ineligible", [R], None),
    ("A16-pref", f"Preferred Qualifications\nEducation:\n- {Y}", "eligible", [P], None),
    ("A16-req", f"Requirements\nEducation:\n- {Y}", "ineligible", [R], None),
    ("A17-pref", f"Preferred Qualifications\n**Education:**\n- {Y}", "eligible", [P], None),
    ("A17-req", f"Requirements\n**Education:**\n- {Y}", "ineligible", [R], None),
    ("A18-pref", f"Preferred Qualifications\nEducation\nExperience\n- {Y}", "eligible", [P], None),
    ("A18-req", f"Requirements\nEducation\nExperience\n- {Y}", "ineligible", [R], None),
    ("A19-pref", f"Preferred Qualifications\n{G}\nexperience\n- {Y}", "eligible", [P], None),
    ("A19-req", f"Requirements\n{G}\nexperience\n- {Y}", "ineligible", [R], None),
    ("A20", f"Preferred Qualifications\n{G}\nExperience\n- {Y}", "ineligible", [R], None),
    ("A21", f"Preferred Qualifications\n**Required Qualifications:**\n- {Y}", "ineligible", [R], None),
    ("A22", f"Preferred Qualifications\n✅ Requirements\n- {Y}", "ineligible", [R], None),
    ("A23", f"Preferred Qualifications\n## Minimum Qualifications\n- {Y}", "ineligible", [R], None),
    ("A24", f"Requirements\n- Experience with ✅ Preferred Qualifications.\n- {Y}", "ineligible", [R], None),
    ("A25", f"Requirements\n- Experience with **Preferred** tools.\n- {Y}", "ineligible", [R], None),
    ("A26", "Requirements\n- 5 years of experience with **Python**.", "ineligible", [RS], None),
    ("A27", f"**Preferred Qualifications:\n- {Y}", "ineligible", [R], None),
    ("A28", f"#LI-AW\n- {Y}", "ineligible", [R], None),
    ("A29", f"✅ Preferred Qualifications for this role include:\n- {Y}", "ineligible", [R], None),
    ("A30", f"### Preferred skills and experience\n- {Y}", "ineligible", [R], None),
    ("A31", f"✅Preferred Qualifications\n- {Y}", "ineligible", [R], None),
    ("M01", f"Required/Preferred\n- {Y}", "ineligible", [R], None),
    ("M02-mixed", f"Preferred & Required Qualifications\n- {Y}", "ineligible", [R], None),
    ("M02-control", f"Preferred Skills & Experience\n- {Y}", "eligible", [P], None),
    ("M03", f"Required / Preferred:\nEducation\n- {Y}", "ineligible", [R], None),
    ("M04", f"Preferred Qualifications\n- {G}\nRequired / Preferred:\n- {Y}", "ineligible", [R], None),
    # M05/H58 control: base hedges `Bonus / Requirements` (H58). Pinned as base reads it:
    # eligible with a preferred row, verified against origin/main before writing (§5 note).
    ("M05", f"Bonus / Requirements\n- {Y}", "eligible", [P], None),
    # M06 control: base reads `Preferred But Not Required` as required (the negated
    # mandatory word is excluded from the veto, and the heading is no hedge on base).
    ("M06", f"Preferred But Not Required\n- {Y}", "ineligible", [R], None),
    ("S01-pref", f"✅ Preferred Qualifications\n\n- {Y}", "eligible", [P], None),
    ("S01-req", f"✅ Required Qualifications\n\n- {Y}", "ineligible", [R], None),
    ("S05", f"✅ Preferred Qualifications\n- {G}\n\nWe require 8 years of experience.", "ineligible", [R], None),
    ("S09", f"✅ Preferred Qualifications\nRequirements: • {Y}", "ineligible", [R], None),
    ("S10", f"Nice to have: • {G} • Requirements: • {Y}", "ineligible", [R], None),
    ("S20", "Must Have:\n- A bachelor's degree.", "uncertain", [], None),
    # Part 2: Recommended as Preferred-equivalent (design §3). Expectations from §5
    # plus, for every "same as Preferred twin" row, the base checkout's Preferred body
    # (see report). Divergences the brief flagged are pinned explicitly:
    ("B01-rec", f"Recommended Qualifications\n- {Y}", "eligible", [P], Y),
    ("B01-req", f"Required Qualifications\n- {Y}", "ineligible", [R], Y),
    ("B02-rec", f"Recommended:\n- {S}", "eligible", [PS], None),
    ("B02-req", f"Mandatory:\n- {S}", "ineligible", [RS], None),
    ("B03-rec", f"**Recommended Qualifications:**\n- {S}", "eligible", [PS], "5 years of experience in"),
    ("B03-req", f"**Required Qualifications:**\n- {S}", "ineligible", [RS], None),
    ("B04-rec", f"__Recommended Skills__\n- {Y}", "eligible", [P], Y),
    ("B04-req", f"__Required Skills__\n- {Y}", "ineligible", [R], None),
    ("B05-rec", f"Recommended Skills and Experience\n- {Y}", "eligible", [P], None),
    ("B05-req", f"Required Skills and Experience\n- {Y}", "ineligible", [R], None),
    ("B06-rec", f"Recommended Education & Experience:\n- {Y}", "eligible", [P], None),
    ("B06-req", f"Required Education & Experience:\n- {Y}", "ineligible", [R], None),
    ("B07-rec", f"RECOMMENDED SKILLS AND EXPERIENCE:\n- {S}", "eligible", [PS], None),
    ("B07-req", f"REQUIRED SKILLS AND EXPERIENCE:\n- {S}", "ineligible", [RS], None),
    ("B08-rec", f"Recommended/Preferred\n- {Y}", "eligible", [P], None),
    ("B08-req", f"Required/Preferred\n- {Y}", "ineligible", [R], None),
    ("B09-rec", f"Preferred & Recommended Qualifications\n- {Y}", "eligible", [P], None),
    ("B09-req", f"Preferred & Required Qualifications\n- {Y}", "ineligible", [R], None),
    ("B10-rec", f"Education & Experience Recommended:\n- {Y}", "eligible", [P], None),
    ("B10-req", f"Education & Experience Required:\n- {Y}", "ineligible", [R], None),
    ("B11", f"Required and Recommended\n- {Y}", "ineligible", [R], None),
    ("B12", f"Recommended and Required\n- {Y}", "ineligible", [R], None),
    ("B13", f"Recommended & Required Qualifications:\n- {Y}", "ineligible", [R], None),
    ("B14", f"Required / Recommended:\nEducation\n- {Y}", "ineligible", [R], None),
    ("B15", f"Required / Preferred:\nEducation\n- {Y}", "ineligible", [R], None),
    ("B16", f"Education & Recommended Qualifications\n- {Y}", "ineligible", [R], None),
    ("B17", f"Recommended Minimum Qualifications\n- {Y}", "ineligible", [R], None),
    ("B18", f"Not Recommended Qualifications\n- {Y}", "ineligible", [R], None),
    ("B19", f"Unrecommended Qualifications\n- {Y}", "ineligible", [R], None),
    ("B20", f"Recommended Qualifications\n- Required: {Y}", "ineligible", [R], None),
    ("B21", f"Recommended Qualifications\n- Must have {Y}", "ineligible", [R], None),
    ("B22", "Recommended Qualifications\n- 5 years of experience is required.", "ineligible", [R], None),
    ("B23", f"Recommended Qualifications\n- Minimum: {Y}", "ineligible", [R], None),
    ("B24-rec", "Recommended Qualifications\n- Minimum 5 years of experience.", "eligible", [P], None),
    ("B24-req", "Required Qualifications\n- Minimum 5 years of experience.", "ineligible", [R], None),
    ("B25", "Requirements:\n- 5 years of experience implementing recommended security controls.", "ineligible", [R], None),
    ("B29-rec", f"Recommended Qualifications:\n- {L}", "eligible", [CLR_PU], None),
    ("B29-req", f"Required Qualifications:\n- {L}", "uncertain", [CLR_U1, CLR_U2], None),
    ("B30-rec", "Recommended Qualifications\n- U.S. citizenship.", "uncertain", [], None),
    ("B30-req", "Requirements\n- U.S. citizenship.", "uncertain", [["work_auth:us_citizen_standalone_required", "required", "unknown"]], None),
    ("B31-rec", "Recommended Qualifications\n- 3-5 years of experience.", "eligible", [RANGE_P], None),
    ("B31-req", "Requirements:\n- 3-5 years of experience.", "uncertain", [RANGE_R], None),
    ("B32-rec", f"Recommended Qualifications\n- Experience: {Y}", "eligible", [P], None),
    ("B33-rec", f"Recommended Qualifications\n- {A}", "uncertain", [U], None),
    ("B33-req", f"Required Qualifications\n- {A}", "uncertain", [U], None),
    ("B34", "Recommended Qualifications\n- Master's degree in Computer Science.", "eligible", [MP], None),
    ("S02-rec", f"Recommended Qualifications\n\n  \n\n\t\n- {Y}", "eligible", [P], None),
    ("S02-req", f"Requirements\n\n  \n\n\t\n- {Y}", "ineligible", [R], None),
    ("S04", f"Recommended Qualifications\n- {G}\nWe require 8 years of experience.", "ineligible", [R], None),
    ("S06", f"Recommended Qualifications\n{G}\n\n  \nWe require 8 years of experience.", "ineligible", [R], None),
    ("S08", f"Recommended Qualifications\n{G}\nWhat you'll bring:\n- {Y}", "ineligible", [R], None),
    ("S17", f"Recommended Qualifications\n- {G}\nRequired / Preferred:\n- {Y}", "ineligible", [R], None),
    ("S18", "Recommended Qualifications\n", "uncertain", [], None),
    ("S19", "Requirements:\n- Strong written communication skills.", "uncertain", [], None),
    # Fix round 2 (C1-C6, K1-K3). Expectations from the brief.
    ("C1a-decorated", f"Recommended Qualifications\n**Required and Recommended Qualifications:**\n- {Y}", "ineligible", [R], None),
    ("C1b-plain", f"Recommended Qualifications\nRequired and Recommended Qualifications\n- {Y}", "ineligible", [R], None),
    ("C1c-amp", f"Recommended Qualifications\nRecommended & Required Skills\n- {Y}", "ineligible", [R], None),
    ("C2a-bold-must", f"Preferred Qualifications\n**Must Have Skills:**\n- {Y}", "ineligible", [R], None),
    ("C2b-hash-reqqual", f"Preferred Qualifications\n## Requirements & Qualifications\n- {Y}", "ineligible", [R], None),
    ("C2c-check-minreq", f"Preferred Qualifications\n✅ Minimum Requirements:\n- {Y}", "ineligible", [R], None),
    ("C3a-bullet-sublabel", f"Preferred Qualifications\n- {G}\n- Experience:\n- {Y}", "ineligible", [R], None),
    ("C3b-past-bound", f"Preferred Qualifications\n{G}\nEducation:\n{Y}", "ineligible", [R], None),
    ("C5a-pin", f"📌 Recommended Qualifications:\n- {Y}", "eligible", [P], Y),
    ("C5a-pin-twin", f"📌 Preferred Qualifications:\n- {Y}", "eligible", [P], Y),
    ("C5b-bold", f"**Recommended Qualifications**:\n- {Y}", "eligible", [P], Y),
    ("C5b-bold-twin", f"**Preferred Qualifications**:\n- {Y}", "eligible", [P], Y),
    ("C5c-quote", f"> Recommended Skills:\n- {Y}", "eligible", [P], None),
    ("C5d-bullet", f"- Recommended:\n- {Y}", "eligible", [P], None),
    ("C6-chain", f"Recommended Qualifications\n## Education:\nExperience\n- {Y}", "eligible", [P], None),
    ("K1a-double-colon-in", f"**Preferred::**\n- {Y}", "ineligible", [R], None),
    ("K1b-colon-both", f"**Preferred:**:\n- {Y}", "ineligible", [R], None),
    ("K1c-qual-both", f"**Preferred Qualifications:**:\n- {Y}", "ineligible", [R], None),
    ("K1d-underscore", f"__Preferred Qualifications:__:\n- {Y}", "ineligible", [R], None),
    ("K1e-check-double", f"✅ **Preferred:**: \n- {Y}", "ineligible", [R], None),
    ("K1f-mixed-control", f"Preferred Qualifications\n**Required / Preferred::**\n- {Y}", "eligible", [P], None),
    ("K2a-plus-mixed", f"Preferred Qualifications\nPreferred + Required Qualifications\n- {Y}", "ineligible", [R], None),
    ("K2b-plus-pref", f"Preferred + Recommended Qualifications\n- {Y}", "eligible", [P], None),
    ("K3a-trail-out", "**Preferred Qualifications**: \n- 5 years of experience.", "eligible", [P], None),
    ("K3b-trail-in", "**Preferred Qualifications:** \n- 5 years of experience.", "eligible", [P], None),
    ("K3c-trail-hash", "## **Preferred Qualifications:** \n- 5 years of experience.", "eligible", [P], None),
    ("K3d-trail-rec", "**Recommended Qualifications**: \n- 5 years of experience.", "eligible", [P], None),
    ("K3e-crlf-bold", "## **Preferred Qualifications:**\r\n- 5 years of experience in audit.", "eligible", [PS], None),
]


@pytest.mark.parametrize(
    "label,body,verdict,rows,bar",
    CASES,
    ids=[c[0] for c in CASES],
)
def test_heading_follow_cases(catalog, label, body, verdict, rows, bar) -> None:  # type: ignore[no-untyped-def]
    result, got = _run(catalog, body)
    assert result.verdict == verdict
    assert got == sorted(rows)
    if bar is not None:
        # (offset): every P/R row's span quotes the exact bar text at its expected
        # occurrence -- the occurrence on the governed item line, never just `in`. The
        # stored span is the pattern's own match, which ends before the sentence
        # terminator; `bar` is that match's text (for a scoped bar it stops at `in`).
        item_line = body.rfind("\n- ")
        search_from = item_line if item_line >= 0 else 0
        bar_text = bar.rstrip(".")
        expected_start = body.index(bar_text, search_from)
        spans = [tuple(r.jd_locator["span"]) for r in result.requirements]
        assert spans, "offset case wrote no row"
        for start, end in spans:
            assert body[start:end] == bar_text
            assert start == expected_start


def test_s12_t175_escape_keeps_required_unknown(catalog) -> None:  # type: ignore[no-untyped-def]
    for body in (
        f"✅ Preferred Qualifications\n- {A}",
        f"✅ Required Qualifications\n- {A}",
    ):
        result, rows = _run(catalog, body)
        assert result.verdict == "uncertain"
        assert rows == [U]


def test_s14_missing_fact_distinguishes_preferred_from_required_unknown(catalog) -> None:  # type: ignore[no-untyped-def]
    pref, pref_rows = _run(catalog, f"**Preferred:**\n- {Y}", FACTS_NO_YEARS)
    req, req_rows = _run(catalog, f"**Required:**\n- {Y}", FACTS_NO_YEARS)
    assert pref_rows == [PU]
    assert req_rows == [U]


def test_emoji_variation_selector_keeps_the_envelope(catalog) -> None:
    """`✅️` (U+2705 + U+FE0F) is the approved emoji with its variation selector.
    The span is the bar text in the bullet, at its expected occurrence."""
    pref_body = "✅️ Preferred Qualifications\n- 5 years of experience."
    req_body = "✅️ Required Qualifications\n- 5 years of experience."
    for body, verdict, rows in (
        (pref_body, "eligible", [P]),
        (req_body, "ineligible", [R]),
    ):
        result, got = _run(catalog, body)
        assert result.verdict == verdict
        assert got == sorted(rows)
        spans = [tuple(r.jd_locator["span"]) for r in result.requirements]
        assert spans
        bar_text = Y.rstrip(".")
        for start, end in spans:
            assert body[start:end] == bar_text
            assert start == body.index(bar_text, body.rfind("\n- "))


def test_a_muted_heading_writes_no_preferred_view_row(catalog) -> None:  # type: ignore[no-untyped-def]
    """1c semantics (T215/D-595): a neutral noun before the preference mutes the
    heading's hedge, so no heading-view preferred row may be written for its bar."""
    result, rows = _run(catalog, f"Education & Preferred Qualifications\n- {Y}")
    assert result.verdict == "ineligible"
    assert rows == [["experience_years:total_years_minimum", "required", "unmet"]]


def test_b26_b27_internship_and_contract_stay_required(catalog) -> None:  # type: ignore[no-untyped-def]
    """Design §3.2: internship/contract stay required under Recommended exactly as
    under Preferred -- no pattern-id special case, the same alias path."""
    for body, expected in (
        (f"Recommended Qualifications\n- {INTERNSHIP_BAR}", [INTERNSHIP_R]),
        (f"Preferred Qualifications\n- {INTERNSHIP_BAR}", [INTERNSHIP_R]),
        (f"Recommended Qualifications\n- {K}", [CONTRACT_R]),
        (f"Preferred Qualifications\n- {K}", [CONTRACT_R]),
    ):
        result, rows = _run(catalog, body, FACTS_B2628)
        assert result.verdict == "ineligible"
        assert rows == expected


def test_b28_recommended_bold_clears_only_the_years_bar(catalog) -> None:  # type: ignore[no-untyped-def]
    rec, rec_rows = _run(
        catalog, f"**Recommended Qualifications:**\n- {INTERNSHIP_BAR}\n- {K}\n- {Y}", FACTS_B2628
    )
    req, req_rows = _run(
        catalog, f"**Required Qualifications:**\n- {INTERNSHIP_BAR}\n- {K}\n- {Y}", FACTS_B2628
    )
    assert rec.verdict == "ineligible"
    assert rec_rows == sorted([INTERNSHIP_R, CONTRACT_R, P])
    assert req.verdict == "ineligible"
    assert req_rows == sorted([INTERNSHIP_R, CONTRACT_R, R])


def test_s11_recommended_then_required_offsets(catalog) -> None:  # type: ignore[no-untyped-def]
    body = f"Recommended Qualifications\n- {Y}\nRequired Qualifications\n- {Y}"
    result, rows = _run(catalog, body)
    assert rows == sorted([P, R])
    by_rule = {r.rule_id: tuple(r.jd_locator["span"]) for r in result.requirements}
    bar = Y.rstrip(".")
    first = body.index(bar)
    second = body.index(bar, first + 1)
    assert by_rule["experience_years:total_years_preferred"][0] == first
    assert by_rule["experience_years:total_years_minimum"][0] == second
    for start, end in by_rule.values():
        assert body[start:end] == bar


def test_s13_s16_recommended_t175_and_clearance(catalog) -> None:  # type: ignore[no-untyped-def]
    # S13 rows are the Preferred twin's on base (oracle): the OR arm is waived to
    # required/unknown AND also carried as preferred -- S13's "years U" names the
    # required arm; the full twin multiset is asserted here.
    s13, s13_rows = _run(catalog, f"Recommended Qualifications\n- A master's degree.\nOR\n- {Y}")
    assert s13.verdict == "uncertain"
    assert s13_rows == sorted([U, P])
    s16, s16_rows = _run(catalog, f"Recommended Qualifications\nEducation\n- {L}")
    assert s16.verdict == "eligible"
    assert s16_rows == [CLR_PU]


def test_sunnydata_inline_heading_closes_the_sublabel_exemption(catalog) -> None:  # type: ignore[no-untyped-def]
    """fix: an inline heading with its own content closes the first-line sub-label
    exemption. The degree bar under it is required -- `Education:` (colon) and
    `Education` (no colon) alike -- while a whole-line `Nice to have:` heading
    still passes the sub-label through to a preferred degree row."""
    sunny_colon = (
        "Nice to have: Databricks data engineering or machine learning certification.\n"
        "Education:\n"
        "Bachelor’s Degree in Computer Science or Engineering related field."
    )
    sunny_plain = sunny_colon.replace("Education:", "Education")
    for body in (sunny_colon, sunny_plain):
        result, rows = _run(catalog, body)
        assert rows == [["degree:bachelor_in_field_listed", "required", "met"]]
        assert all(r[0] != "degree:bachelor_in_field_listed_preferred" for r in rows)
    control, control_rows = _run(
        catalog, "Nice to have:\nEducation:\nBachelor’s Degree in Computer Science."
    )
    assert control_rows and control_rows[0][0] == "degree:bachelor_in_field_listed_preferred"
    assert control_rows == [["degree:bachelor_in_field_listed_preferred", "preferred", "met"]]


@pytest.mark.parametrize(
    ("body", "row"),
    [
        # A clause-scope pattern splits the heading at its colon, so the heading UNIT does not
        # cover its line; the line is still a whole-line heading and the sub-label passes.
        (
            "Preferred Qualifications:\nEducation\n- Ability to obtain a Secret clearance",
            ["clearance:clearance_preferred", "preferred", "unknown"],
        ),
        # A bulleted heading line: the unit starts after the bullet.
        ("* Preferred Qualifications:\nEducation\n- 5 years of experience.", P),
    ],
)
def test_a_whole_line_heading_opens_the_sublabel_exemption_whatever_its_units(
    catalog, body: str, row: list[str]
) -> None:  # type: ignore[no-untyped-def]
    """The exemption keys on the LINE-level heading test, not on the heading unit spanning the line."""
    _, rows = _run(catalog, body)
    assert rows == [row]


def test_recommended_parity_sweep_all_seven_families(catalog) -> None:  # type: ignore[no-untyped-def]
    """Design §6 parity: one bar per family that `Preferred Qualifications:` hedges
    on base, read identically under `Recommended Qualifications:` -- met, unmet
    and missing facts. Expectations are the base Preferred rows (oracle)."""
    base = {"highest_degree": "bachelor", "field_of_study": "computer_science", "total_years_experience": 2}
    cases = [
        # experience_years: met / unmet / missing
        ("Preferred Qualifications:\n- 1 years of experience.", {**base}, [["experience_years:total_years_preferred", "preferred", "met"]]),
        ("Preferred Qualifications:\n- 5 years of experience.", {**base}, [P]),
        ("Preferred Qualifications:\n- 5 years of experience.", {"highest_degree": "bachelor", "field_of_study": "computer_science"}, [PU]),
        # degree: met / unmet / missing (field-listed preferred; span starts at the bullet)
        ("Preferred Qualifications:\n- Bachelor's degree in Computer Science.", {**base}, [["degree:bachelor_in_field_listed_preferred", "preferred", "met"]]),
        ("Preferred Qualifications:\n- Bachelor's degree in Computer Science.", {"highest_degree": "none", "field_of_study": "computer_science", "total_years_experience": 2}, [["degree:bachelor_in_field_listed_preferred", "preferred", "unmet"]]),
        ("Preferred Qualifications:\n- Bachelor's degree in Computer Science.", {"total_years_experience": 2}, [["degree:bachelor_in_field_listed_preferred", "preferred", "unknown"]]),
        # clearance: unknown (absent fact) both ways; no met form exists for a preferred clearance bar
        ("Preferred Qualifications:\n- Ability to obtain a Secret clearance", {**base}, [CLR_PU]),
        ("Preferred Qualifications:\n- Ability to obtain a Secret clearance", {"highest_degree": "bachelor", "field_of_study": "computer_science"}, [CLR_PU]),
        ("Preferred Qualifications:\n- Ability to obtain a Secret clearance", {**base, "security_clearance": {"scheme": "us", "level": "secret", "obtainable": True}}, [CLR_PU]),
        # work_auth: no preferred row on base (citizenship under a preference heading
        # drops) -- Recommended must drop identically, never required-unknown.
        ("Preferred Qualifications:\n- U.S. citizenship.", {**base}, []),
        ("Preferred Qualifications:\n- U.S. citizenship.", {"highest_degree": "bachelor", "field_of_study": "computer_science", "total_years_experience": 2, "work_authorization": {"status": "us_citizen"}}, []),
        # internship / contract: required on base and on Recommended alike.
        ("Preferred Qualifications:\n- This is an internship role.", {**base, "internship_preference": "exclude", "employment_type_preference": "fte_only"}, [INTERNSHIP_R]),
        ("Preferred Qualifications:\n- This position is a contract role.", {**base, "internship_preference": "exclude", "employment_type_preference": "fte_only"}, [CONTRACT_R]),
        # student_status: a required row the hedge does not reach; Recommended alike.
        ("Preferred Qualifications:\n- You must be currently enrolled in a degree program.", {**base}, [["student_status:current_enrollment_required", "required", "unknown"]]),
        ("Preferred Qualifications:\n- You must be currently enrolled in a degree program.", {**base, "education_timing": {"currently_enrolled": True}}, [["student_status:current_enrollment_required", "required", "met"]]),
    ]
    for pref_body, facts_dict, expected in cases:
        rec_body = pref_body.replace("Preferred", "Recommended")
        rec, rec_rows = _run(catalog, rec_body, Facts.model_validate(facts_dict))
        pref, pref_rows = _run(catalog, pref_body, Facts.model_validate(facts_dict))
        assert rec_rows == sorted(expected), rec_body
        assert rec_rows == pref_rows, (pref_body, rec_body)
        assert rec.verdict == pref.verdict


def test_s15_crlf_offsets(catalog) -> None:  # type: ignore[no-untyped-def]
    pref_body = "📌 Preferred Qualifications:\r\n- 5 years of experience."
    req_body = "📌 Required Qualifications:\r\n- 5 years of experience."
    for body, verdict, rows in (
        (pref_body, "eligible", [P]),
        (req_body, "ineligible", [R]),
    ):
        result, got = _run(catalog, body)
        assert result.verdict == verdict
        assert got == sorted(rows)
        spans = [tuple(r.jd_locator["span"]) for r in result.requirements]
        assert spans
        bar_text = Y.rstrip(".")
        for start, end in spans:
            assert body[start:end] == bar_text
            assert start == body.index(bar_text, body.rfind("\n- "))


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("✅ Preferred Qualifications", "preference"),
        ("✅ Required Qualifications", "terminator"),
        ("📌 Preferred Qualifications:", "preference"),
        ("📌 Minimum Qualifications:", "terminator"),
        ("**Preferred:**", "preference"),
        ("**Required:**", "terminator"),
        ("**Preferred**:", "preference"),
        ("__Preferred Qualifications__", "preference"),
        ("### Nice to have", "preference"),
        ("### Must Have", "terminator"),
        ("- Preferred:", "preference"),
        ("> Required Skills:", "terminator"),
        ("## **Preferred Qualifications:**", "preference"),
        ("## Education:", "sublabel"),
        ("Education:", "sublabel"),
        ("**Education:**", "sublabel"),
        ("Required/Preferred", "terminator"),
        ("Preferred & Required Qualifications", "terminator"),
        ("Preferred Qualifications", "preference"),
        ("Requirements", "terminator"),
        ("Bonus / Requirements", None),
        ("Preferred But Not Required", None),
        ("**Preferred Qualifications:", None),
        ("✅Preferred Qualifications", None),
        ("✅ Preferred Qualifications for this role include:", None),
        ("### Preferred skills and experience", None),
        ("#LI-AW", None),
        ("## Python", None),
        ("✅ Compensation", None),
    ],
)
def test_classify_heading_line(line: str, expected: str | None) -> None:
    assert _classify_heading_line(line) == expected


@pytest.mark.parametrize(
    "head",
    [
        "✅ Preferred Qualifications",
        "**Preferred Qualifications:**",
        "## **Preferred Qualifications:**",
        "- Preferred:",
        "**Recommended Qualifications**: ",
    ],
)
def test_a_decorated_heading_reading_is_a_prefix_of_the_stored_body(head: str) -> None:
    """`_views` maps offsets in the reading back onto the stored body from the heading unit's
    offset, so the reading keeps the envelope (`✅ Preferred:`), never `Preferred:` alone; the
    Recommended alias is the one rewrite, and it only renames the preference word."""
    body = f"{head}\n- 5 years of experience."
    units = split_units(body, "sentence")
    reading = _heading_reading(body, units, 0)
    assert reading is not None and reading.endswith(":")
    raw = reading[:-1].replace("Preferred", "Recommended") if "Recommended" in head else reading[:-1]
    assert body.startswith(raw, units[0][0])
    assert reading[:-1].strip("*#✅ -") == "Preferred"


def test_heading_text_never_reduces_across_an_opening_emphasis() -> None:
    """A27: `**` is emphasis, not a bullet, so `**Preferred Qualifications:` (unbalanced) is not reduced."""
    assert _heading_text("**Preferred Qualifications:") == "**Preferred Qualifications:"
    assert _heading_text("* Preferred Qualifications:") == "* Preferred:"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("recommended", None),
        ("recommended skills", None),
        ("Recommended skills and experience", None),
        ("Recommended", "preference"),
        ("recommended qualifications:", "preference"),
    ],
)
def test_a_recommended_heading_meets_a_preferred_headings_capitalisation_rules(
    line: str, expected: str | None
) -> None:
    """`Recommended X` is a heading exactly when `Preferred X` would be (H104's sentence-case rule)."""
    assert _classify_heading_line(line) == expected


# Codex verification round: a Title Case binding or mixed label the header test rejects (lowercase `and`, a comma) still ends an
# earlier preference, and `__` emphasis with an outside colon reads as its `**` twin.
@pytest.mark.parametrize(
    ("body", "verdict", "rows"),
    [
        (f"Recommended Qualifications\n**Must Have Skills and Experience:**\n- {Y}", "ineligible", [R]),
        (f"Preferred Qualifications\n**Must-Have and Nice-to-Have Skills:**\n- {Y}", "ineligible", [R]),
        (f"Preferred Qualifications\n**Required, Preferred and Bonus Skills:**\n- {Y}", "ineligible", [R]),
        (f"__Recommended Qualifications__:\n- {Y}", "eligible", [P]),
        (f"__Preferred Qualifications__:\n- {Y}", "eligible", [P]),
        # Controls: a Title Case label with no binding word stays content.
        (f"Preferred Qualifications\n**Strong Communication Skills**\n- {Y}", "eligible", [P]),
        (f"Preferred Qualifications\n## Python and Go\n- {Y}", "eligible", [P]),
    ],
)
def test_title_case_terminators_and_underscore_colon_forms(catalog, body: str, verdict: str, rows: list) -> None:  # type: ignore[no-untyped-def]
    result, got = _run(catalog, body)
    assert (result.verdict, got) == (verdict, sorted(rows))
