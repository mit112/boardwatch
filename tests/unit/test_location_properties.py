"""Properties of the location resolver: order, repetition, union and separators
do not change a reading, and junk text never raises."""

import random
import unicodedata

from hypothesis import example, given
from hypothesis import strategies as st

from boardwatch.rank.location_data import (
    AMBIGUOUS_REGIONS,
    CITIES_BY_ISO3,
    COUNTRY_NAMES_BY_ISO3,
    FOREIGN_CITY_CODES,
    ISO3166_ALPHA2,
    ISO3166_ALPHA3,
    NON_US_ISO3,
    NON_US_REGIONS,
    POLICY_ONLY,
    REGIONS_TO_ISO3,
    US_CITIES,
    US_MARKERS,
    US_STATE_ABBREVS,
    US_STATE_NAMES,
    USA_PACK,
)
from boardwatch.rank.location_gate import (
    _SEGMENT_SPLIT,
    classify_location,
    resolve_countries,
)

# Characters that must not break the resolver: line/paragraph separators, NEL,
# NBSP, zero-width space, BOM, a combining accent, CR, VT, FF, NUL, astral.
_WEIRD = (
    "\u2028", "\u2029", "\u0085", "\u00a0", "\u200b", "\ufeff",
    "\u0301", "\r", "\x0b", "\x0c", "\x00", "\U0001f600",
)

# Every documented separator (`location_gate._SEGMENT_SPLIT`).
_SEPARATORS = (";", "|", "/", "\u2022", " or ")

# One hand-written place per reading, so the exact expected value is known
# without consulting either catalog.
_HAND_US = ("Austin", "Boston, MA", "US", "United States")
_HAND_FOREIGN = (
    ("Toronto", "CAN"),
    ("Canada", "CAN"),
    ("London", "GBR"),
    ("United Kingdom", "GBR"),
    ("Berlin", "DEU"),
    ("Germany", "DEU"),
    ("Tokyo", "JPN"),
    ("Japan", "JPN"),
    ("Sydney", "AUS"),
    ("Australia", "AUS"),
)
_HAND_UNKNOWN = ("Blorptown", "Remote", "Hybrid", "Worldwide", "")

# Companion entries a US entry must beat whatever they resolve to.
_OTHERS = ("Toronto, Canada", "London, United Kingdom", "EMEA", "Worldwide",
           "Remote", "Blorptown", "", "Germany")

# Words with no catalog token in them, for the glued-token control.
_JUNK_WORDS = ("blorptown", "xqz", "qqqq", "wurtz")

# (token, ISO-3) pairs where the token alone names exactly that country.
_COUNTRY_TOKENS = tuple(
    (token, iso3)
    for iso3, tokens in sorted(COUNTRY_NAMES_BY_ISO3.items())
    for token in sorted(tokens)
)
_CITY_TOKENS = tuple(
    (token, iso3)
    for iso3, tokens in sorted(CITIES_BY_ISO3.items())
    for token in sorted(tokens)
)

# A token joins safely with every separator only when no separator pattern
# occurs inside it; the shipped tokens are all safe, this keeps it that way.
_PLACE_TOKENS = tuple(
    token for token, _iso3 in _COUNTRY_TOKENS + _CITY_TOKENS + tuple(
        (city, "USA") for city in sorted(US_CITIES)
    ) if not _SEGMENT_SPLIT.search(token)
)
_FOREIGN_AND_US_PLACES = _PLACE_TOKENS + _HAND_US

# Every US form the pack reads: state code suffix, state name suffix, US city,
# country marker and bare token.
_US_FORMS = tuple(
    [f"Blorptown, {code.upper()}" for code in sorted(US_STATE_ABBREVS)]
    + [f"Blorptown, {name}" for name in sorted(US_STATE_NAMES)]
    + sorted(US_CITIES)
    + sorted(set(US_MARKERS) | set(USA_PACK.bare_tokens))
)

# Single-word ASCII tokens, for the glued-inside-a-longer-word property.
_GLUED_TOKENS = tuple(sorted({
    token
    for tokens in (
        set(US_CITIES), set(US_STATE_NAMES), set(NON_US_REGIONS),
        set(AMBIGUOUS_REGIONS), set(US_MARKERS), set(USA_PACK.bare_tokens),
        *(set(tokens) for tokens in COUNTRY_NAMES_BY_ISO3.values()),
        *(set(tokens) for tokens in CITIES_BY_ISO3.values()),
    )
    for token in tokens
    if token.isascii() and token.isalpha()
}))

# Policy words the module names: the two the ticket pins, plus every shipped one.
_POLICY_WORDS = ("Remote", "Hybrid") + tuple(
    word.capitalize() for word in sorted(POLICY_ONLY) if word and word.isalpha()
)


def _plain(token: str) -> str:
    """The catalog token with combining marks stripped, accents and all."""
    decomposed = unicodedata.normalize("NFKD", token)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


_text = st.text(
    alphabet=st.one_of(
        st.sampled_from(_WEIRD),
        st.characters(blacklist_categories=("Cs",)),
    ),
    max_size=24,
)
_places = st.lists(st.sampled_from(_FOREIGN_AND_US_PLACES), max_size=6)
_any_texts = st.lists(_text, max_size=6)


def test_hand_written_places_read_exactly() -> None:
    for place in _HAND_US:
        assert classify_location([place]) == "us"
        assert resolve_countries([place]) == frozenset({"USA"})
    for place, iso3 in _HAND_FOREIGN:
        assert classify_location([place]) == "non_us"
        assert resolve_countries([place]) == frozenset({iso3})
    for place in _HAND_UNKNOWN:
        assert classify_location([place]) == "unknown"
        assert resolve_countries([place]) == frozenset()


@given(locations=_any_texts)
@example(locations=[])
@example(locations=[""])
@example(locations=["\x00\u2028\U0001f600"])
def test_any_text_never_raises_and_stays_documented(locations: list[str]) -> None:
    assert classify_location(locations) in {"us", "non_us", "unknown"}
    resolved = resolve_countries(locations)
    assert isinstance(resolved, frozenset)
    assert resolved <= ISO3166_ALPHA3


@given(
    parts=st.lists(
        st.one_of(st.sampled_from(_FOREIGN_AND_US_PLACES), _text),
        min_size=1,
        max_size=4,
    ),
    separator=st.sampled_from(("", " ", ";", ",", "|", "/", "\u2022", " or ", "-")),
)
@example(parts=["Toronto"], separator=",")
@example(parts=["\u200b"], separator=" or ")
def test_tokens_buried_in_noise_never_raise(parts: list[str], separator: str) -> None:
    locations = [separator.join(parts)]
    assert classify_location(locations) in {"us", "non_us", "unknown"}
    assert resolve_countries(locations) <= ISO3166_ALPHA3


@given(locations=_places, seed=st.integers())
@example(locations=["Austin", "Toronto"], seed=0)
def test_list_order_and_repetition_change_nothing(
    locations: list[str], seed: int
) -> None:
    shuffled = list(locations)
    random.Random(seed).shuffle(shuffled)
    assert resolve_countries(shuffled) == resolve_countries(locations)
    assert classify_location(shuffled) == classify_location(locations)
    repeated = locations + locations[:1]
    assert resolve_countries(repeated) == resolve_countries(locations)
    assert classify_location(repeated) == classify_location(locations)


@given(first=_places, second=_places)
@example(first=["Austin"], second=["Toronto"])
@example(first=[], second=[])
def test_resolving_two_lists_is_their_union(first: list[str], second: list[str]) -> None:
    assert resolve_countries(first + second) == (
        resolve_countries(first) | resolve_countries(second)
    )


@given(
    first=st.sampled_from(_FOREIGN_AND_US_PLACES),
    second=st.sampled_from(_FOREIGN_AND_US_PLACES),
    separator=st.sampled_from(_SEPARATORS),
)
@example(first="Austin", second="Toronto", separator=" or ")
@example(first="Toronto", second="Canada", separator="\u2022")
def test_a_separator_joined_pair_reads_as_two_entries(
    first: str, second: str, separator: str
) -> None:
    assert resolve_countries([first + separator + second]) == resolve_countries(
        [first, second]
    )


@given(
    us_place=st.sampled_from(_US_FORMS),
    others=st.lists(st.sampled_from(_OTHERS), max_size=4),
)
@example(us_place="Boston, MA", others=["Toronto, Canada"])
@example(us_place="US", others=[])
def test_one_us_location_makes_the_whole_list_us(
    us_place: str, others: list[str]
) -> None:
    assert classify_location([us_place, *others]) == "us"
    assert classify_location([*others, us_place]) == "us"


def test_every_us_form_on_its_own_is_us() -> None:
    for form in _US_FORMS:
        assert classify_location([form]) == "us"
        assert resolve_countries([form]) == frozenset({"USA"})


def test_a_state_suffix_keeps_any_foreign_city_or_country_name() -> None:
    foreign_names = sorted(
        {token for tokens in COUNTRY_NAMES_BY_ISO3.values() for token in tokens}
        | {token for tokens in CITIES_BY_ISO3.values() for token in tokens}
    )
    checked = 0
    for name in foreign_names:
        for code in sorted(c.upper() for c in US_STATE_ABBREVS):
            # T424: the one exception is a city whose own country (or region) has that code.
            own = {iso3 for iso3, cities in CITIES_BY_ISO3.items() if name in cities}
            if (name, code) in FOREIGN_CITY_CODES or code in {ISO3166_ALPHA2.get(c) for c in own}:
                assert resolve_countries([f"{name}, {code}"]) <= own
                continue
            checked += 1
            assert resolve_countries([f"{name}, {code}"]) == frozenset({"USA"}), (name, code)
    assert checked > 20_000


def test_every_foreign_country_alone_is_non_us_in_every_case() -> None:
    for token, iso3 in _COUNTRY_TOKENS:
        for spelling in (token, token.upper(), token.lower()):
            assert classify_location([spelling]) == "non_us"
            assert resolve_countries([spelling]) == frozenset({iso3})


def test_every_foreign_country_accented_spelling_agrees_with_the_plain_one() -> None:
    for token, iso3 in _COUNTRY_TOKENS:
        accented = "".join(
            ch + "\u0301" if ch in "aeiouAEIOU" else ch for ch in token
        )
        assert resolve_countries([accented]) == frozenset({iso3})
        assert resolve_countries([accented.upper()]) == frozenset({iso3})


def test_every_foreign_city_alone_resolves_and_its_plain_spelling_agrees() -> None:
    for token, _iso3 in _CITY_TOKENS:
        # A city name two countries share names both.
        named = frozenset(iso3 for iso3, cities in CITIES_BY_ISO3.items() if token in cities)
        assert resolve_countries([token]) == named
        assert resolve_countries([_plain(token)]) == named


def test_every_region_alone_resolves_to_exactly_its_countries() -> None:
    for token, iso3s in sorted(REGIONS_TO_ISO3.items()):
        assert resolve_countries([token]) == frozenset(iso3s)
        assert classify_location([token]) == "non_us"


def test_a_region_that_includes_the_us_is_never_decided() -> None:
    for region in sorted(AMBIGUOUS_REGIONS):
        for spelling in (region, region.upper()):
            assert resolve_countries([spelling]) == frozenset()
            assert classify_location([spelling]) == "unknown"


def test_a_catalog_token_glued_in_a_longer_word_fires_nothing() -> None:
    for token in _GLUED_TOKENS:
        for glued in (f"z{token}z", f"q{token}q", f"zz{token}q"):
            assert resolve_countries([glued]) == frozenset()


def test_the_same_gluing_of_a_tokenless_word_also_fires_nothing() -> None:
    for word in _JUNK_WORDS:
        assert resolve_countries([f"zz{word}zz"]) == frozenset()
        assert classify_location([f"zz{word}zz"]) == "unknown"


@given(place=st.sampled_from(_COUNTRY_TOKENS + _CITY_TOKENS))
@example(place=("Toronto", "CAN"))
def test_a_policy_word_beside_a_place_changes_nothing(place: tuple[str, str]) -> None:
    token, iso3 = place
    assert resolve_countries([token]) == frozenset({iso3})
    for word in _POLICY_WORDS:
        for locations in (
            [word, token],
            [token, word],
            [f"{word} - {token}"],
            [f"{token} - {word}"],
            [f"{word}; {token}"],
            [f"{word}, {token}"],
            [f"{token}, {word}"],
            [f"{word} ({token})"],
        ):
            assert resolve_countries(locations) == frozenset({iso3})


def test_lowercase_codes_never_read_as_a_country_or_state_code() -> None:
    for code in sorted(NON_US_ISO3):
        for locations in (
            [code],
            [code.title()],
            [f"Blorptown, {code}"],
            [f"Blorptown, {code.title()}"],
            [f"Remote ({code})"],
            [f"Remote ({code.title()})"],
            [f"{code}-Blorptown"],
            [f"{code.title()}-Blorptown"],
        ):
            assert resolve_countries(locations) == frozenset()
            assert classify_location(locations) == "unknown"


def test_lowercase_in_and_or_suffixes_read_as_nothing() -> None:
    # The upper-case form is the state code; only its case is pinned here.
    assert resolve_countries(["Blorptown, IN"]) == frozenset({"USA"})
    for word in _JUNK_WORDS:
        for locations in (
            [f"{word}, in"],
            [f"{word}, In"],
            [f"{word}, or"],
            [f"{word}, in the office"],
        ):
            assert resolve_countries(locations) == frozenset()
            assert classify_location(locations) == "unknown"


def test_the_uppercase_suffix_codes_do_read_as_their_country() -> None:
    # Contrast for the lowercase property: the same shapes, upper-case as
    # written, are the structural codes the module documents.
    for code in sorted(NON_US_ISO3):
        assert resolve_countries([f"Remote ({code.upper()})"]) == frozenset({code.upper()})
        assert resolve_countries([f"{code.upper()}-Blorptown"]) == frozenset({code.upper()})
