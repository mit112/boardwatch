"""A years bar that is not this person's bar (T474, T483): a second route, a level ladder's higher
rung, an accepted combination of education and experience.

The verdicts over whole sentences are corpus rows (m2386 on). Here: what the verdict cannot show,
and the catalog's refusals.
"""

import re
import time
from pathlib import Path

import pytest
import yaml

from boardwatch.eligibility import other_paths
from boardwatch.eligibility.catalog import CatalogError, bundled_rules_text, load_rules
from boardwatch.eligibility.detect import split_units
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import Facts, Policy
from boardwatch.eligibility.resolve import declared_fields

_POLICY = Policy(families={"experience_years": "blocker", "degree": "ignore"})
_ROUTES = (
    "Bachelor's degree in Computer Science and 5 years of related experience; or\n"
    "Master's degree in Computer Science and 1 year of related experience."
)


def _rationales(tmp_path: Path, body: str, **facts: object) -> list[tuple[str, str]]:
    result = evaluate(body, Facts.model_validate(facts), _POLICY, load_rules(tmp_path))
    return [(r.disposition, r.rationale) for r in result.requirements]


def test_the_waiver_quotes_the_route_the_profile_meets(tmp_path: Path) -> None:
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=1, highest_degree="master")
    assert rows[0] == (
        "unknown",
        "the posting offers another route: or Master's degree in Computer Science and 1 year of "
        "related experience.",
    )


def test_an_undeclared_degree_names_the_missing_field(tmp_path: Path) -> None:
    """The keystone: a rule that reads a field the profile lacks abstains on that field by name."""
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=1)
    assert rows[0] == ("unknown", "missing_profile_field:highest_degree")
    assert "highest_degree" in declared_fields()["experience_years"]


def test_a_degree_not_stated_is_a_missing_field_too(tmp_path: Path) -> None:
    rows = _rationales(
        tmp_path, _ROUTES, total_years_experience=1, highest_degree="prefer_not_to_say"
    )
    assert rows[0] == ("unknown", "missing_profile_field:highest_degree")


def test_a_character_that_only_folds_onto_a_numeral_is_no_level(tmp_path: Path) -> None:
    body = "Level \u0130: 5 years of experience.\nLevel II: 6 years of experience."
    assert {d for d, _ in _rationales(tmp_path, body, total_years_experience=1)} == {"unmet"}


def test_a_route_past_the_bound_is_not_read(tmp_path: Path) -> None:
    """The bound keeps a body of nothing but OR lines linear; eight lines away is still read."""
    far = "Master's degree and 1 year of C# experience."
    near, past = ("9 years of C# experience; or\n" * n + far for n in (8, 9))
    facts = {"total_years_experience": 1, "highest_degree": "master"}
    assert _rationales(tmp_path, near, **facts)[0][0] == "unknown"
    assert _rationales(tmp_path, past, **facts)[0][0] == "unmet"
    near, past = (f"{far[:-1]}; or\n" + "9 years of C# experience; or\n" * n for n in (8, 9))
    assert _rationales(tmp_path, near, **facts)[-1][0] == "unknown"
    assert _rationales(tmp_path, past, **facts)[-1][0] == "unmet"


def test_a_route_with_more_years_than_the_profile_waives_nothing(tmp_path: Path) -> None:
    rows = _rationales(tmp_path, _ROUTES, total_years_experience=0, highest_degree="doctorate")
    assert rows[0][0] == "unmet"


def test_the_waiver_names_the_level_the_bar_belongs_to(tmp_path: Path) -> None:
    body = (
        "Software Developer I\n1 year of C# experience.\n"
        "Software Developer II\nRequirements:\n6 years of C# experience."
    )
    rows = _rationales(tmp_path, body, total_years_experience=1)
    assert rows[1] == (
        "unknown", "the bar belongs to a higher level of this posting: Software Developer II"
    )


_LIVE_BAND = Policy(
    families={"experience_years": "blocker", "degree": "ignore"},
    near_miss_years_ceilings={"experience_years": 1},
)
_KLA = (
    "Doctorate (Academic) Degree and 0 years related work experience; Master's Level Degree and "
    "related work experience of 3 years; Bachelor's Level Degree and related work experience of "
    "5 years"
)


@pytest.mark.parametrize(
    ("degree", "verdict"), [("bachelor", "ineligible"), ("master", "ineligible"),
                            ("doctorate", "uncertain")],
)
def test_each_degree_reads_its_own_item_of_the_list(
    tmp_path: Path, degree: str, verdict: str
) -> None:
    """T482: the master's route reads 3 years, so the doctorate's 0 clears nobody else."""
    facts = Facts.model_validate({"total_years_experience": 1, "highest_degree": degree})
    result = evaluate(_KLA, facts, _LIVE_BAND, load_rules(tmp_path))
    assert result.verdict == verdict
    assert [_KLA[slice(*r.jd_locator["span"])] for r in result.requirements][1:] == [
        "experience of 3 years", "experience of 5 years",
    ]


@pytest.mark.parametrize(("years", "disposition"), [(2, "unknown"), (3, "unknown"), (4, "unmet")])
def test_the_combination_credits_two_years_and_quotes_the_clause(
    tmp_path: Path, years: int, disposition: str
) -> None:
    """T483, the owner's ruling: one year and a master's reach a bar of 3 and not one of 4."""
    body = f"{years} years experience or equivalent combination of education and experience."
    facts = Facts.model_validate({"total_years_experience": 1, "highest_degree": "master"})
    (row,) = evaluate(body, facts, _LIVE_BAND, load_rules(tmp_path)).requirements
    assert row.disposition == disposition
    assert (disposition == "unmet") != row.rationale.endswith(
        "counts as 2 years of it: equivalent combination of education and experience"
    )


def test_an_undeclared_degree_names_the_missing_field_for_a_combination(tmp_path: Path) -> None:
    body = "4 years experience or equivalent combination of education and experience."
    assert _rationales(tmp_path, body, total_years_experience=2) == [
        ("unknown", "missing_profile_field:highest_degree")
    ]
    assert _rationales(tmp_path, body, total_years_experience=1)[0][0] == "unmet"


def _override(tmp_path: Path, key: str, value: object) -> Path:
    document = yaml.safe_load(bundled_rules_text())
    family = next(f for f in document["families"] if f["id"] == "experience_years")
    if value is None:
        del family[key]
    else:
        family[key] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("key", ["route_degrees", "ladder_label", "combination_escape", "combination_years",
                                 "credit_before_count", "credit_worth_verb",
                                 "each_higher_degree", "degree_replaced", "route_link",
                                 "ability_route", "study_route", "beginner_route"])
def test_only_the_years_family_may_declare_the_keys(tmp_path: Path, key: str) -> None:
    """Another family's resolver does not declare `highest_degree`, so a changed degree would
    change its verdict under the same input identity."""
    document = yaml.safe_load(bundled_rules_text())
    value = {
        "route_degrees": {"master": "master"},
        "ladder_label": "level (?P<rung>i)",
        "combination_escape": "combination",
        "combination_years": {"master": 2},
        "credit_before_count": "substitutes for",
        "credit_worth_verb": "substitutes for",
        "each_higher_degree": "each higher degree",
        "degree_replaced": "in lieu of a degree",
        "route_link": "also accepts",
        "ability_route": "or exceptional ability",
        "study_route": "internships count",
        "beginner_route": "new graduates welcome",
    }[key]
    next(f for f in document["families"] if f["id"] == "clearance")[key] = value
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(CatalogError, match="only the family that reads total_years_experience"):
        load_rules(tmp_path)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("route_degrees", {"diploma": "diploma"}, "route_degrees names diploma"),
        ("route_degrees", ["master"], "must map a degree choice to a regex"),
        ("combination_years", {"diploma": 2}, "combination_years names diploma"),
        ("combination_years", {"master": "two"}, "must map a degree choice to whole years"),
        ("combination_years", {}, "combination_escape needs combination_years"),
        ("each_higher_degree", None, "credit_worth_verb and each_higher_degree go together"),
        ("ladder_label", r"level\s+\d", "must capture the level in a group 'rung'"),
    ],
)
def test_the_catalog_refuses_a_key_the_engine_could_not_read(
    tmp_path: Path, key: str, value: object, message: str
) -> None:
    with pytest.raises(CatalogError, match=re.escape(message)):
        load_rules(_override(tmp_path, key, value))


def test_a_priced_degree_names_the_ads_sentence_and_the_missing_field(tmp_path: Path) -> None:
    body = (
        "Bachelor's degree and 4 years of experience. "
        "A Master's degree may substitute for three years of experience."
    )
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert (
        "unknown",
        "the posting states what the profile's degree is worth: A Master's degree may substitute "
        "for three years",
    ) in rows
    assert ("unknown", "missing_profile_field:highest_degree") in _rationales(
        tmp_path, body, total_years_experience=1
    )


def test_an_undeclared_degree_names_the_missing_field_for_a_replaced_degree(
    tmp_path: Path,
) -> None:
    body = "In lieu of technical degree, 4 years experience in programs of similar scope."
    assert _rationales(tmp_path, body, total_years_experience=1) == [
        ("unknown", "missing_profile_field:highest_degree")
    ]


def test_a_route_joined_by_other_wording_keeps_its_own_words_in_the_quote(tmp_path: Path) -> None:
    """The link is read as an OR only inside the cut; the route quoted is the other one."""
    body = (
        "Master's degree and 1 year of experience. Employer also accepts a Bachelor's degree "
        "and 5 years of experience."
    )
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert (
        "unknown",
        "the posting offers another route: Master's degree and 1 year of experience.",
    ) in rows


def _unmet(tmp_path: Path, body: str) -> int:
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    return sum(disposition == "unmet" for disposition, _ in rows)


def test_in_lieu_on_its_own_line_leaves_the_degree_holders_bar(tmp_path: Path) -> None:
    body = (
        "Northwind asks for a Bachelor's degree, plus at least 6 years of software experience\n"
        "In lieu of a degree: at least 10 years of relevant experience"
    )
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert sorted(disposition for disposition, _ in rows) == ["unknown", "unmet"]


def test_in_lieu_after_an_or_leaves_the_count_before_it(tmp_path: Path) -> None:
    body = (
        "Northwind asks for a Bachelor's Degree in Computer Science, Information Technology, "
        "Engineering or related discipline and 5 years of relevant work experience, Master's Degree "
        "in Computer Science, Information Technology/Systems, Engineering or related discipline and "
        "4 years of relevant work experience , or 9 years of experience as a Developer in a "
        "development environment (such as Java) in lieu of a degree"
    )
    assert _unmet(tmp_path, body) >= 1


class _Counted:
    """A pattern that records how many characters each of its scans may read."""

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self.pattern = pattern
        self.scanned = 0

    def finditer(self, text: str, pos: int = 0, endpos: int | None = None) -> object:
        self.scanned += (len(text) if endpos is None else endpos) - pos
        return self.pattern.finditer(text, pos, len(text) if endpos is None else endpos)

    def sub(self, repl: object, text: str) -> str:
        self.scanned += len(text)
        return self.pattern.sub(repl, text)  # type: ignore[arg-type]


_REPEATS = 200


def test_a_posting_is_parsed_once_for_all_the_bars_it_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ad may not stall a run: the work of asking about every bar grows with the body, not
    with the body times its bars."""
    family = load_rules(tmp_path).family("experience_years")
    assert family.credit_worth_verb and family.each_higher_degree and family.route_link
    degrees = {3: family.route_degrees["bachelor"], 4: family.route_degrees["master"]}
    sentence = "Four years of experience. A Master's degree may substitute for one year. "
    body = sentence * _REPEATS
    units = [unit for unit in split_units(body, "sentence") if unit[1].strip()]
    verb = _Counted(family.credit_worth_verb)
    ends = _Counted(other_paths._STATEMENT_END)
    link = _Counted(family.route_link)
    monkeypatch.setattr(other_paths, "_STATEMENT_END", ends)
    for repeat in range(_REPEATS):
        span = (repeat * len(sentence), repeat * len(sentence) + 24)
        assert other_paths.priced_credit(
            body, units, span, verb, family.each_higher_degree, degrees, 4  # type: ignore[arg-type]
        )
        other_paths.second_route(body, units, span, degrees, 1, link)  # type: ignore[arg-type]
    assert verb.scanned == len(body)
    assert ends.scanned <= 400 * _REPEATS
    assert link.scanned == len(body)


def test_a_credit_of_additional_years_is_quoted_to_its_end(tmp_path: Path) -> None:
    body = (
        "Bachelor's degree and 4 years of experience. "
        "A Master's degree may substitute for three additional years of experience."
    )
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert (
        "unknown",
        "the posting states what the profile's degree is worth: A Master's degree may substitute "
        "for three additional years",
    ) in rows


# ---- T483: a degree alone, a preference list, a later level, an entry line ------------------

_ALONE = "Bachelor's degree\nOR Associate's degree and 5 years of experience"
_ALONE_LISTED = (
    "Bachelor's degree Computer Science, Information Systems, or related field\n"
    "OR Associate\u2019s degree (or 18 semester hours of military coursework) and five (5) years of "
    "relevant experience;\nOR High school diploma/GED and eight (8) years of relevant experience"
)


def test_a_degree_alone_names_the_missing_field(tmp_path: Path) -> None:
    rows = _rationales(tmp_path, _ALONE_LISTED, total_years_experience=1)
    assert ("unknown", "missing_profile_field:highest_degree") in rows


def _alone(tmp_path: Path, body: str) -> tuple[int, str] | None:
    family = load_rules(tmp_path).family("experience_years")
    assert family.degree_alone_or is not None
    ranks = load_rules(tmp_path).degree_ranks
    degrees = {ranks[choice]: rx for choice, rx in family.route_degrees.items()}
    at = body.index("5 years")
    units = [unit for unit in split_units(body, "sentence") if unit[1].strip()]
    return other_paths.degree_alone(
        body, units, (at, at + 7), family.degree_alone_or, degrees
    )


def test_a_degree_alone_is_the_route_above_the_bars_own(tmp_path: Path) -> None:
    found = _alone(tmp_path, _ALONE)
    assert found is not None and found[1] == "Bachelor's degree"


@pytest.mark.parametrize(
    "body",
    [
        "Bachelor's degree\nor Associate's degree and 5 years of experience",
        "Associate's degree and 5 years of experience\nOR Bachelor's degree preferred",
        "Associate's degree\nOR Bachelor's degree and 5 years of experience",
        "A Bachelor's or Master's Degree with a minimum of 5 years of experience",
        "Bachelor's degree and Associate's degree and 5 years of experience",
    ],
    ids=["lowercase-or", "preferred", "lower-degree", "one-route", "and"],
)
def test_what_is_no_degree_alone(tmp_path: Path, body: str) -> None:
    assert _alone(tmp_path, body) is None


@pytest.mark.parametrize(
    ("heading", "preference"),
    [
        ("Preferred Qualifications:", True),
        ("Additional or preferred qualifications", True),
        ("PREFERRED SKILLS AND EXPERIENCE:", True),
        ("Preferred Education, Experience, & Skills", True),
        ("**Nice to Haves:**", True),
        ("Desired Qualifications", True),
        ("Bonus Points If You Have:", True),
        ("Education & Preferred Qualifications", False),
        ("Qualifications & Desired Skills", False),
        ("Desired Skills and Requirements", False),
        ("Preferred and Mandatory Skills", False),
        ("Preferred Skills Experience:", False),
        ("Preferred: Java", False),
        ("Preferred Skills, and Experience", True),
        ("Preferred Skills, andExperience", False),
    ],
)
def test_which_lines_head_a_preference_list(
    tmp_path: Path, heading: str, preference: bool
) -> None:
    family = load_rules(tmp_path).family("experience_years")
    assert family.preference_heading is not None
    assert (family.preference_heading.fullmatch(heading) is not None) is preference


def test_a_long_list_of_nouns_is_no_slow_heading(tmp_path: Path) -> None:
    family = load_rules(tmp_path).family("experience_years")
    assert family.preference_heading is not None
    start = time.perf_counter()
    assert family.preference_heading.fullmatch("preferred skills" + ", skills" * 24 + " x") is None
    # Two readings of each comma's space took seconds here; one takes microseconds.
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    ("heading", "disposition"),
    [
        ("Bonus Points If You Have:", "unknown"),
        ("Bonus points if you have:", "unknown"),
        ("Bonus points", "unknown"),
        ("bonus:", "unknown"),
        ("- bonus", "unknown"),
        ("### **Nice-to-Haves**", "unknown"),
        ("Additional or preferred qualifications", "unknown"),
        ("Preferred experience", "unmet"),
        ("Desired qualifications", "unmet"),
        ("### Preferred skills", "unmet"),
        ("Education and preferred qualifications", "unmet"),
        ("Bonus points are paid each quarter", "unmet"),
        ("Our stack", "unmet"),
    ],
)
def test_a_bar_under_a_bonus_or_marked_heading_rejects_nobody_however_it_is_spelled(
    tmp_path: Path, heading: str, disposition: str
) -> None:
    """T519. The catalog lists each; detection knows a heading only bare and with capitals. A
    sentence-case "Preferred ..." or "Desired ..." was measured and left as it is (T433)."""
    body = f"Requirements:\nPython\n\n{heading}\n5 years of experience with Java"
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert [row[0] for row in rows] == [disposition]


@pytest.mark.parametrize("heading", ["bonus", "bonus:", "- bonus", "Bonus"])
def test_a_bar_after_the_wish_list_still_rejects_however_short_the_heading_is(
    tmp_path: Path, heading: str
) -> None:
    """T519. A heading replaced by a longer word moved the bar into the list above it."""
    body = f"Requirements:\n- Python\n\n{heading}\n- Kubernetes\n\n5+ years of experience with Java"
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert [row[0] for row in rows] == ["unmet"]


@pytest.mark.parametrize(
    "between",
    [
        "What this role is not",
        "Practical details",
        "Required Qualifications",
        "What you will bring",
        "- Rust\nOur team ships weekly",
        "Rust\n\nOur team ships weekly",
    ],
)
def test_a_preference_list_ends_before_the_next_section(tmp_path: Path, between: str) -> None:
    body = f"Nice to have\n{between}\nBachelor's degree and 5 years of experience"
    rows = _rationales(tmp_path, body, total_years_experience=1, highest_degree="master")
    assert rows == [("unmet", "1 < 5")]


@pytest.mark.parametrize(
    "key",
    ["preference_section_end", "preference_mandate", "preference_heading", "later_rung"],
)
def test_the_catalog_refuses_half_a_preference_list_and_a_rung_with_no_noun(
    tmp_path: Path, key: str
) -> None:
    document = yaml.safe_load(bundled_rules_text())
    family = next(f for f in document["families"] if f["id"] == "experience_years")
    if key == "later_rung":
        family[key] = "for the engineer 2"
    else:
        del family[key]
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(CatalogError, match=key):
        load_rules(tmp_path)


@pytest.mark.parametrize(
    ("bar", "read"),
    [
        ("Bachelor's degree and 5 years of experience", True),
        ("Minimum Experience: 5 years", False),
        ("5 years of experience is required.", False),
        ("Minimum 5 years of experience", False),
    ],
    ids=["a-wish", "its-own-label", "required", "minimum"],
)
def test_a_bar_with_a_label_or_a_mandate_of_its_own_is_no_wish(
    tmp_path: Path, bar: str, read: bool
) -> None:
    family = load_rules(tmp_path).family("experience_years")
    assert family.preference_heading and family.preference_section_end and family.preference_mandate
    body = f"Preferred Qualifications:\n{bar}"
    at = body.index("5 years") if "Experience:" not in bar else body.index("Experience:")
    found = other_paths.preference_list(
        body,
        (at, body.index("5 years") + 7),
        family.preference_heading,
        family.preference_section_end,
        family.preference_mandate,
    )
    assert (found is not None) is read


# T530. The live near-miss band hides nothing here: with a ceiling of 1 a bar of 2 years rejects a
# profile of 1, unless the ad itself says otherwise. Sentences are from ads; what each must give is
# read from the ad, not from the rule.
_STRICT = Policy(
    families={"experience_years": "blocker", "degree": "ignore"},
    near_miss_years_ceilings={"experience_years": 1},
)


def _strict(tmp_path: Path, body: str, years: int = 1) -> str:
    facts = Facts.model_validate({"total_years_experience": years, "highest_degree": "master"})
    return evaluate(body, facts, _STRICT, load_rules(tmp_path)).verdict


@pytest.mark.parametrize(
    "body",
    [
        "2+ years of software engineering experience (full-time or substantive internships count)",
        "2+ years of software engineering (includes internships)",
        "2+ years of professional or internship software development experience.",
        "2+ years of academic or work experience with Programming Language such as C, C++, Java",
        "2+ years building production software, or equivalent depth from internships",
        "2+ years of software development experience with C++ through coursework or industry roles",
        "2+ years of software development experience. Relevant internship experience may count.",
        "3+ years of software engineering experience, including internships",
    ],
)
def test_a_bar_that_counts_study_does_not_reject(tmp_path: Path, body: str) -> None:
    assert _strict(tmp_path, body) == "uncertain"


@pytest.mark.parametrize(
    "body",
    [
        "Two years of post-grad work experience as a software engineer, exclusive of internships.",
        "3+ years of non-internship professional software development experience",
        "2+ years of software development experience",
        "2+ years of software development experience beyond internships or coursework",
        "2+ years of software development experience. Internships cannot count toward this.",
        "2+ years of software development experience and mentoring interns through internships",
        "2+ years of software development experience\nMentor students through internships",
        "2+ years of software development experience and a degree or foreign academic equivalent",
        "5+ years of professional software development experience. Internships and co-ops count.",
    ],
    ids=["exclusive", "non-intern", "plain", "beyond", "cannot", "mentoring",
         "other-line", "academic", "too-far"],
)
def test_a_bar_that_does_not_count_study_still_rejects(tmp_path: Path, body: str) -> None:
    assert _strict(tmp_path, body) == "ineligible"


@pytest.mark.parametrize(
    "words",
    [
        "New grads with exceptional background are encouraged to apply too.",
        "Exceptional recent graduates considered.",
        "We are open to professionals with a few years of experience and ambitious new graduates.",
        "For new graduates: a solid educational background in Computer Science.",
        "Early-career candidates are welcome.",
        "0-2 years of software development or related technical experience.",
    ],
)
def test_an_ad_that_invites_beginners_is_not_closed_by_its_years(
    tmp_path: Path, words: str
) -> None:
    bar = "years of software development experience"
    assert _strict(tmp_path, f"2+ {bar}\n{words}") == "uncertain"
    # The invitation does not turn a bar far above the profile into an entry-level job.
    assert _strict(tmp_path, f"5+ {bar}\n{words}") == "ineligible"
    assert _strict(tmp_path, f"3+ {bar}\n{words}") == "uncertain"
    assert _strict(tmp_path, f"3+ {bar}\n{words}", years=0) == "ineligible"


@pytest.mark.parametrize(
    "words",
    [
        "This role is not suited for new graduates.",
        "We are not considering new grads.",
        "No new grads will be considered.",
        "New graduates will not be considered.",
        "Applications from new graduates will not be accepted.",
        "New grads are not encouraged to apply.",
        "New graduates cannot be considered.",
        "We will not be considering new graduates.",
        "Unfortunately we aren't considering new grads.",
        "We are no longer considering new graduates.",
        "You will mentor new graduates.",
        "Paid time off: 15 days (0-3 years), 20 days (3+ years).",
    ],
)
def test_words_that_invite_nobody_leave_the_bar(tmp_path: Path, words: str) -> None:
    body = f"2+ years of software development experience\n{words}"
    assert _strict(tmp_path, body) == "ineligible"


def test_both_answers_quote_the_ad(tmp_path: Path) -> None:
    facts = Facts.model_validate({"total_years_experience": 1, "highest_degree": "master"})
    for body, rationale in (
        (
            "2+ years of software engineering (includes internships)",
            "the posting counts study or internships: "
            "2+ years of software engineering (includes internships",
        ),
        (
            "2+ years of software engineering experience\nEarly-career candidates are welcome.",
            "the posting invites beginners: Early-career candidates are welcome",
        ),
    ):
        rows = evaluate(body, facts, _STRICT, load_rules(tmp_path)).requirements
        assert [(r.disposition, r.rationale) for r in rows] == [("unknown", rationale)]
