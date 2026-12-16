"""The literal prefilter (`eligibility/literals.py`, T421) must never change what `detect` finds.

It is sound only if every skipped unit could not have matched, so the load-bearing tests compare
`detect` with the filter on against `detect` with it switched off, over every corpus body, and
check each derived literal set against the regex it came from.
"""

from __future__ import annotations

import dataclasses
import re

import pytest

from boardwatch.eligibility import detect as detect_module
from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.detect import Detection, detect, split_units
from boardwatch.eligibility.engine import digested_modules
from boardwatch.eligibility.literals import (
    ODD_CASE,
    literals_of,
    may_match,
    never_matches,
    required_literals,
)
from tests.pipeline.test_eligibility_corpus import CASES
from tests.unit.test_eligibility_heading_context import HEADING_CASES


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> RulesCatalog:
    return load_rules(tmp_path_factory.mktemp("rules") / "no-override")


@pytest.fixture(scope="module")
def families(catalog: RulesCatalog) -> frozenset[str]:
    return frozenset(family.id for family in catalog.families)


def _everything(found: list[Detection]) -> list[tuple[object, ...]]:
    return [(d.family, d.pattern.id, d.span, sorted(d.values.items()), d.abstained) for d in found]


def _both(body: str, catalog: RulesCatalog, families: frozenset[str]):
    monkey = pytest.MonkeyPatch()
    filtered = _everything(detect(body, catalog, enabled_families=families))
    monkey.setattr(detect_module, "required_literals", lambda _regex: ())
    monkey.setattr(detect_module, "never_matches", lambda _regex: False)
    try:
        reference = _everything(detect(body, catalog, enabled_families=families))
    finally:
        monkey.undo()
    return filtered, reference


# ------------------------------------------------------------------ soundness over the catalog


def test_every_bundled_pattern_filters_only_what_it_cannot_match(catalog: RulesCatalog) -> None:
    """(i) Whenever a pattern's regex matches a unit, the literal test says "may match"."""
    bodies = [case[1] for case in CASES] + [case[1] for case in HEADING_CASES]
    patterns = [p for family in catalog.families for p in family.patterns]
    checked = matched = 0
    for body in bodies:
        for scope in ("sentence", "clause"):
            for _offset, unit in split_units(body, scope):
                low = None if ODD_CASE.search(unit) else unit.lower()
                for pattern in patterns:
                    if pattern.regex.search(unit) is None:
                        continue
                    matched += 1
                    sets = required_literals(pattern.regex)
                    assert low is None or may_match(low, sets), (pattern.id, unit)
                checked += 1
    assert matched > 500 and checked > 1000  # the corpus really exercised the patterns


def test_detect_is_identical_with_and_without_the_filter(
    catalog: RulesCatalog, families: frozenset[str]
) -> None:
    """The whole output, ordered, over every corpus and heading-context body."""
    differing = []
    for label, body, *_rest in [*CASES, *HEADING_CASES]:
        filtered, reference = _both(body, catalog, families)
        if filtered != reference:
            differing.append(label)
    assert differing == []


def test_every_pattern_is_filtered_or_cannot_match(catalog: RulesCatalog) -> None:
    """A pattern with no derivable literal is a silent slowdown, so name it here."""
    unfiltered_patterns = [
        p.id
        for family in catalog.families
        for p in family.patterns
        if not required_literals(p.regex) and not never_matches(p.regex)
    ]
    assert unfiltered_patterns == []


def test_the_derivation_module_is_part_of_the_engine_version() -> None:
    assert "literals.py" in digested_modules()


# ------------------------------------------------------------------ the derivation itself


@pytest.mark.parametrize(
    ("regex", "expected"),
    [
        ("citizen|permanent resident", (("citizen", "permanent resident"),)),  # alternation
        ("colou?r", (("color", "colour"),)),  # optional char
        ("foo(?:bar)?baz", (("foobarbaz", "foobaz"),)),  # optional group stays a literal run
        ("a+bcd", (("bcd",), ("a",))),  # repeat min 1 is required, min 1 sets rank below
        ("x*yz", (("yz",),)),  # repeat min 0 is NOT required
        ("(?:ab)*cd", (("cd",),)),
        ("(?:foo\\d|bar\\d)+", (("bar", "foo"),)),  # repeat min 1 of branches
        ("(?<=foo)bar", (("bar",),)),  # lookbehind text is not consumed
        ("bar(?=baz)", (("bar",),)),  # lookahead text is not consumed
        ("(?<!no )bar", (("bar",),)),  # negative lookbehind
        ("[abc]def", (("adef", "bdef", "cdef"),)),  # char class of literals
        ("[a-c]def", (("def",),)),  # a range is no literal
        ("[^x]yz", (("yz",),)),  # negated class is no literal
        ("\\d+", ()),  # nothing literal at all
        ("foo|\\d+", ()),  # one unconstrained branch drops the whole alternation
        ("(?i:Foo)bar", (("foo",), ("bar",))),  # inline flag group: its body is no exact run
        ("(?P<w>wor)d\\s+(?P=w)", (("word",),)),  # a backreference adds nothing
        ("ABC", (("abc",),)),  # literals are lower-case
        ("café au lait", ((" au lait",), ("caf",))),  # a non-ASCII literal ends the run
        ("(?:foo|bar)baz", (("barbaz", "foobaz"),)),
        # The parser factors `y` out of both arms; it is put back before each arm, and the set
        # `{"y"}` it leaves behind is implied by `{"year", "yr"}`, so it is dropped.
        ("years?\\d|yrs?\\d", (("year", "yr"),)),
    ],
)
def test_derived_literal_sets(regex: str, expected: tuple[tuple[str, ...], ...]) -> None:
    """(ii) Written by hand from the regex, never from the module's own output."""
    assert literals_of(regex, re.IGNORECASE) == expected


def test_a_never_matching_pattern_is_recognised() -> None:
    assert never_matches(re.compile("(?!)"))
    assert not never_matches(re.compile("(?!x)"))
    assert not never_matches(re.compile("abc"))


@pytest.mark.parametrize("regex", ["citizen|permanent resident", "colou?r", "[abc]def", "a+bcd"])
def test_a_derived_set_holds_for_every_match(regex: str) -> None:
    """Each set is necessary: a text the regex matches contains one literal of every set."""
    compiled = re.compile(regex, re.IGNORECASE)
    sets = literals_of(regex, re.IGNORECASE)
    for text in ["Citizen", "PERMANENT RESIDENT", "Colour", "cdef", "aaBCD", "xx aabcd yy"]:
        if compiled.search(text):
            assert may_match(text.lower(), sets), (regex, text)


def test_odd_case_characters_are_exactly_those_ignorecase_folds_onto_ascii() -> None:
    """The constant is checked against the regex engine itself, not copied from the ticket."""
    folding = {
        chr(code)
        for code in range(128, 0x30000)
        if any(re.fullmatch(letter, chr(code), re.IGNORECASE) for letter in "abcdefghijklmnopqrstuvwxyz0123456789")
    }
    assert folding == set("İıſK")
    assert all(ODD_CASE.search(char) for char in folding)


# ------------------------------------------------------------------ the four odd characters


@pytest.mark.parametrize(
    ("body", "pattern_id"),
    [
        ("We cannot offer sponsorſhip for this role.", "no_sponsorship_offered"),
        ("Must be a U.S. cİtizen.", "us_citizen_required"),
        ("Must be a U.S. cıtizen.", "us_citizen_required"),
        ("Applicants must be authorized to worK in the US without sponsorship.", "us_authorization_required"),
    ],
)
def test_a_character_ignorecase_folds_onto_ascii_still_detects(
    body: str, pattern_id: str, catalog: RulesCatalog, families: frozenset[str]
) -> None:
    """(iii) Lower-casing "İ" or "ſ" does not give the ASCII letter, so a unit holding one
    must never be skipped."""
    filtered, reference = _both(body, catalog, families)
    assert pattern_id in [row[1] for row in reference]
    assert filtered == reference


# ------------------------------------------------------------------ heading views


def _with_regex(catalog: RulesCatalog, pattern_id: str, regex: str) -> RulesCatalog:
    """The bundled catalog with one pattern's regex swapped, the rest of its spec unchanged."""
    family = next(f for f in catalog.families if any(p.id == pattern_id for p in f.patterns))
    patterns = tuple(
        dataclasses.replace(p, regex=re.compile(regex, re.IGNORECASE)) if p.id == pattern_id else p
        for p in family.patterns
    )
    swapped = dataclasses.replace(family, patterns=patterns)
    return dataclasses.replace(
        catalog, families=tuple(swapped if f is family else f for f in catalog.families)
    )


@pytest.mark.parametrize(
    ("body", "regex"),
    [
        # Every literal is in the heading; the bullet alone holds none.
        ("Nice to have:\n- 5 years of experience.", r"nice to have:\s*(?P<years>\d+) years"),
        # One literal spans the join between heading and bullet.
        ("Nice to have:\n- 5 years of experience.", r"nice to have: (?P<years>\d+) years"),
        # The heading is rewritten before it is joined: "Recommended" reads as "Preferred".
        ("Recommended:\n- 5 years of experience.", r"preferred: (?P<years>\d+) years"),
    ],
)
def test_a_preferred_match_that_exists_only_in_the_heading_view_still_detects(
    body: str, regex: str, catalog: RulesCatalog
) -> None:
    """(iv) No bundled pattern needs its heading's words, so the heading view is exercised with a
    pattern swapped in whose literals the bullet alone does not hold."""
    swapped = _with_regex(catalog, "total_years_preferred", regex)
    families = frozenset({"experience_years"})
    filtered, reference = _both(body, swapped, families)
    assert [row[1] for row in reference] == ["total_years_preferred"]
    assert filtered == reference


def test_a_text_with_an_odd_case_character_is_never_filtered() -> None:
    sets = literals_of("citizen", re.IGNORECASE)
    hay = detect_module._Hay.of(["a resident", "a c\u0130tizen"], [0, 1])
    assert hay.may_match(sets) == {1}  # the plain resident is out; the unfilterable text stays
    plain = detect_module._Hay.of(["a resident", "a citizen"], [0, 1])
    assert plain.may_match(sets) == {1}
