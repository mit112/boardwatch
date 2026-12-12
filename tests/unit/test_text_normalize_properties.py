"""Property tests for HTML-to-text and identity normalization.

Expected values are literals from the modules' own comments and docstrings,
or built by hand here. Nothing is derived by calling the code under test.
"""

from __future__ import annotations

import hashlib
import html as html_module

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from boardwatch.core.html_text import (
    HiddenReport,
    _convert,
    hidden_report,
    html_to_text,
    unescape_html_field,
)
from boardwatch.core.normalize import (
    canonical_location,
    canonical_locations,
    content_hash,
    normalize_body,
    normalize_company,
    normalize_title,
)
from boardwatch.core.posting_identity import normalized_locations

SPECIALS = [
    "\u2028", "\u2029", "\x85", "\u00a0", "\u200b", "\ufeff",
    "e\u0301", "\r", "\x0b", "\x0c", "\U0001f600", "\x00",
]
# Characters the module removes everywhere, with no exception for their neighbours.
ALWAYS_REMOVED = [
    "\u200b", "\u2060", "\ufeff",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
    "\U000e0000", "\U000e007f",
]
BLOCK_TAGS = ["p", "div", "section", "article", "blockquote", "h2", "pre", "li"]
INLINE_TAGS = ["span", "b", "i", "em", "strong", "code", "small", "a"]
_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8)


def _assert_clean_lines(out: str) -> None:
    assert "\n\n" not in out
    for line in out.split("\n"):
        assert line == line.strip()
        assert line != "" or out == ""
    for char in ALWAYS_REMOVED:
        assert char not in out


def _wrap(tags: list[str], inner: str) -> str:
    opened = "".join(f"<{tag}>" for tag in tags)
    closed = "".join(f"</{tag}>" for tag in reversed(tags))
    return f"{opened}{inner}{closed}"


# --- html_to_text: shape on any input ---------------------------------------------------

_TEXT_ALPHABET = list("abcXYZ 09<>/&;=\"'\n\t.,e\u0301") + [
    char for char in SPECIALS if len(char) == 1
] + ["\u200c", "\u200d", "\u0645", "\u202e", "\U000e0041", "\x00"]


@given(st.text(alphabet=_TEXT_ALPHABET, max_size=200))
def test_any_text_never_raises_and_output_lines_are_clean(raw: str) -> None:
    _assert_clean_lines(html_to_text(raw))


@given(depth=st.integers(min_value=0, max_value=50), tag=st.sampled_from(BLOCK_TAGS + INLINE_TAGS))
def test_nested_html_to_depth_50_never_raises(depth: int, tag: str) -> None:
    page = f"<{tag}>" * depth + "deepmarker" + f"</{tag}>" * depth
    out = html_to_text(page)
    assert out == "deepmarker"
    _assert_clean_lines(out)


@given(data=st.data())
def test_visible_markers_survive_once_and_in_order(data: st.DataObject) -> None:
    count = data.draw(st.integers(min_value=1, max_value=6))
    chunks: list[str] = []
    markers: list[str] = []
    for index in range(count):
        marker = f"marker{index:02d}word"
        tags = data.draw(st.lists(st.sampled_from(BLOCK_TAGS + INLINE_TAGS), max_size=3))
        chunks.append(_wrap(tags, marker))
        markers.append(marker)
        if index + 1 < count:
            chunks.append(data.draw(st.sampled_from(["", " ", "\n", "  "])))
    out = html_to_text("".join(chunks))
    _assert_clean_lines(out)
    for marker in markers:
        assert out.count(marker) == 1
    positions = [out.index(marker) for marker in markers]
    assert positions == sorted(positions)


# --- html_to_text: hidden markup ---------------------------------------------------------

BLOCK_HIDDEN = [
    "<div hidden>{}</div>",
    '<p style="display:none">{}</p>',
    '<p style="visibility:hidden">{}</p>',
    '<p style="opacity:0">{}</p>',
    '<p style="font-size:0px">{}</p>',
    '<p style="color:transparent">{}</p>',
    '<div style="height:0;overflow:hidden">{}</div>',
    '<div style="position:absolute;left:-9999px">{}</div>',
    '<div style="position:absolute;clip:rect(0,0,0,0)">{}</div>',
]
INLINE_HIDDEN = [
    '<span style="display:none">{}</span>',
    '<span style="opacity:0">{}</span>',
    "<span hidden>{}</span>",
    "<noscript>{}</noscript>",
    "<template>{}</template>",
    "<script>{}</script>",
    "<style>{}</style>",
]
SECRET = "zzsecretzz"


@pytest.mark.parametrize("template", BLOCK_HIDDEN)
@given(left=_WORD, right=_WORD)
def test_hidden_block_marker_dropped_visible_neighbours_kept(
    template: str, left: str, right: str
) -> None:
    assume(left != right)
    out = html_to_text(left + template.format(SECRET) + right)
    assert SECRET not in out
    assert out == f"{left}\n{right}"


@pytest.mark.parametrize("template", INLINE_HIDDEN)
@given(left=_WORD, right=_WORD)
def test_hidden_inline_marker_dropped_visible_neighbours_kept(
    template: str, left: str, right: str
) -> None:
    assume(left != right)
    out = html_to_text(left + template.format(SECRET) + right)
    assert SECRET not in out
    assert out == f"{left}{right}"


@pytest.mark.parametrize("tag", BLOCK_TAGS)
def test_a_block_tag_between_two_words_separates_them_by_a_line(tag: str) -> None:
    if tag == "li":
        assert html_to_text("<ul><li>alpha</li><li>beta</li></ul>") == "alpha\nbeta"
    else:
        assert html_to_text(f"alpha<{tag}>beta</{tag}>gamma") == "alpha\nbeta\ngamma"


@pytest.mark.parametrize("tag", INLINE_TAGS)
def test_an_inline_tag_splitting_one_word_does_not_split_it(tag: str) -> None:
    assert html_to_text(f"<p>spon<{tag}>sor</{tag}>ship</p>") == "sponsorship"


def test_br_separates_by_a_line() -> None:
    assert html_to_text("<p>alpha<br>beta</p>") == "alpha\nbeta"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("spon\u200bsor\u200bship", "sponsorship"),
        ("spon\u200csor\u2060ship\ufeff", "sponsorship"),
        ("a\u200db", "ab"),
        ("US \u202ecitizen\u202c only", "US citizen only"),
        ("Go\U000e0041\U000e0042", "Go"),
        ("\u2066Go\u2069", "Go"),
        # A joiner between two emoji stays: it is part of the ligature.
        ("Engineer \U0001f469\u200d\U0001f4bb", "Engineer \U0001f469\u200d\U0001f4bb"),
    ],
)
def test_invisible_characters_the_module_removes(text: str, expected: str) -> None:
    assert html_to_text(f"<p>{text}</p>") == expected


# --- hidden_report -----------------------------------------------------------------------


@given(data=st.data())
def test_hidden_report_does_not_change_the_text(data: st.DataObject) -> None:
    left = data.draw(_WORD)
    right = data.draw(_WORD)
    template = data.draw(st.sampled_from(BLOCK_HIDDEN + INLINE_HIDDEN))
    page = f"<p>{left}\u200b</p>" + template.format(SECRET) + f"<p>{right}</p>"
    report = HiddenReport()
    assert _convert(page, report) == html_to_text(page)
    assert SECRET not in html_to_text(page)


@given(data=st.data())
def test_a_clean_page_reports_nothing(data: st.DataObject) -> None:
    marker = data.draw(_WORD)
    tags = data.draw(st.lists(st.sampled_from(BLOCK_TAGS + INLINE_TAGS), max_size=3))
    report = hidden_report(_wrap(tags, marker))
    assert sum(report.elements.values()) == 0
    assert sum(report.characters.values()) == 0
    assert sum(report.kept.values()) == 0


def test_hidden_report_counts_each_class_and_keeps_aria_hidden() -> None:
    page = (
        '<p style="display:none">a</p><div hidden>b</div>'
        '<div aria-hidden="true">kept</div><p>x\u200by</p>'
    )
    report = hidden_report(page)
    assert dict(report.elements) == {"display_none": 1, "hidden_attr": 1}
    assert report.characters["zero_width"] == 1
    assert sum(report.characters.values()) == 1
    assert dict(report.kept) == {"aria_hidden": 1}
    assert html_to_text(page) == "kept\nxy"


# --- unescape_html_field -------------------------------------------------------------------


@given(w1=_WORD, w2=_WORD, w3=_WORD)
def test_wholly_escaped_markup_equals_the_same_markup_unescaped(
    w1: str, w2: str, w3: str
) -> None:
    markup = f"<p>{w1} <b>{w2}</b> &amp; done.</p><ul><li>{w3}</li></ul>"
    assert unescape_html_field(html_module.escape(markup)) == markup


@given(w=_WORD)
def test_wholly_double_escaped_markup_outer_encoded(w: str) -> None:
    markup = f"<p>{w}</p>"
    assert unescape_html_field(html_module.escape(html_module.escape(markup)), outer_encoded=True) == markup


@given(w1=_WORD, w2=_WORD)
def test_real_markup_with_a_quoted_tag_comes_back_unchanged(w1: str, w2: str) -> None:
    page = f"<p>{w1} the &lt;div&gt; tag, 5 &gt; 3 &amp;amp; {w2}</p>"
    assert unescape_html_field(page) == page
    assert unescape_html_field(page, outer_encoded=True) == page


def test_plain_text_field_is_left_alone_without_outer_encoding() -> None:
    assert unescape_html_field("Tom &amp; Jerry") == "Tom &amp; Jerry"
    assert unescape_html_field("Tom &amp; Jerry", outer_encoded=True) == "Tom & Jerry"
    assert unescape_html_field("plain text") == "plain text"


# --- normalize_body / normalize_title / normalize_company / content_hash -------------------

_TOKENS = [
    "word", "Go", "C++", "C#", "123", "café", "소프트웨어", "\U0001f600",
    " ", "  ", "\t", "\n", "\r", "\x0b", "\x0c", "\u00a0", "\u2028", "\x85",
    ".", ",", "-", "+", "#", "@", "_", "e\u0301", "\x00",
]
_TEXTY = st.lists(st.sampled_from(_TOKENS), max_size=12).map("".join)


@given(_TEXTY)
def test_normalize_body_applied_twice_equals_once(text: str) -> None:
    assert normalize_body(normalize_body(text)) == normalize_body(text)


@given(_TEXTY)
def test_normalize_title_applied_twice_equals_once(text: str) -> None:
    assert normalize_title(normalize_title(text)) == normalize_title(text)


@given(st.lists(st.sampled_from([*_TOKENS, "Inc", "LLC", "Labs", "in", "c"]), max_size=12).map("".join))
@example("Inc Inc")
@example("Co")
@example("tech labs nologies")
def test_normalize_company_applied_twice_equals_once(text: str) -> None:
    assert normalize_company(normalize_company(text)) == normalize_company(text)


def test_normalize_exact_values() -> None:
    assert normalize_body("  A\u00a0B\tC\u2028D ") == "a b c d"
    assert normalize_title("Sr. Software Engineer (Backend) - Remote") == (
        "sr software engineer backend remote"
    )
    assert normalize_title("iOS_Engineer") == "ios engineer"
    assert normalize_title("백엔드 개발자") == "백엔드 개발자"
    assert normalize_company("Stripe, Inc.") == "stripe"
    assert normalize_company("Acme LLC") == "acme"
    assert normalize_company("Coinbase") == "coinbase"
    assert normalize_company("Globex Corporation") == "globex corporation"
    assert normalize_company("Palantir Technologies") == "palantir"


def test_content_hash_is_sha256_of_the_normalized_body() -> None:
    assert content_hash("  Hello\n  WORLD ") == hashlib.sha256(b"hello world").hexdigest()


def test_c_plus_plus_c_sharp_and_c_titles_stay_different() -> None:
    assert normalize_title("C++ Developer") == "c plus plus developer"
    assert normalize_title("C# Developer") == "c sharp developer"
    assert normalize_title("C Developer") == "c developer"


_WS_RUNS = [" ", "  ", "\t", "\n", "\r", "\x0b", "\x0c", "\u00a0", "\u2028", "\u2029", "\x85"]


@given(
    words=st.lists(
        st.text(alphabet="abcdefghij", min_size=2, max_size=8), min_size=1, max_size=5
    ),
    separators=st.lists(st.sampled_from(_WS_RUNS), min_size=1, max_size=6),
    case=st.sampled_from(["upper", "lower", "title"]),
)
def test_whitespace_and_case_changes_never_change_content_hash(
    words: list[str], separators: list[str], case: str
) -> None:
    plain = " ".join(words)
    variant = separators[0]
    for index, word in enumerate(words):
        variant += getattr(word, case)()
        if index + 1 < len(words):
            variant += separators[1 + index % (len(separators) - 1)] if len(separators) > 1 else " "
    variant += separators[-1]
    assert content_hash(variant) == content_hash(plain)


@given(
    words=st.lists(
        st.text(alphabet="abcdefghij", min_size=2, max_size=8), min_size=1, max_size=5
    ),
    data=st.data(),
)
def test_a_changed_word_always_changes_content_hash(words: list[str], data: st.DataObject) -> None:
    index = data.draw(st.integers(min_value=0, max_value=len(words) - 1))
    changed = [*words[:index], "zchanged", *words[index + 1 :]]
    assert content_hash(" ".join(changed)) != content_hash(" ".join(words))


# --- canonical_location / canonical_locations ---------------------------------------------

_CITIES = [
    "Austin", "San Francisco", "New York", "Washington", "London", "Remote",
    "Orange County", "San Francisco County", "Tbilisi", "Seattle", "Costa Mesa",
    "County Cork",
]
_TAILS = [
    "", ", TX", ", Texas", ", California", ", CA", ", United States", ", US", ", USA",
    ", Office", ", San Francisco Office", ", CA (OC-00)", ", Georgia",
    ", United Kingdom", ", ON, Canada", ", Ireland", ", DC", ", District of Columbia",
    " (IND)", " (Costa Rica)",
]
_LOCATION = st.builds(lambda city, tail: city + tail,
                      st.sampled_from(_CITIES), st.sampled_from(_TAILS))


@given(_LOCATION)
def test_canonical_location_is_idempotent(location: str) -> None:
    once = canonical_location(location)
    assert canonical_location(once) == once


@given(st.lists(_LOCATION, min_size=1, max_size=5))
def test_canonical_locations_ignores_order_and_repeats(locations: list[str]) -> None:
    expected = canonical_locations(locations)
    assert canonical_locations(list(reversed(locations))) == expected
    assert canonical_locations(locations + locations) == expected
    assert expected == sorted(expected)
    assert len(expected) >= 1


def test_canonical_locations_of_nothing_is_empty() -> None:
    assert canonical_locations([]) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Austin, Texas, United States", "austin, tx"),
        ("Austin, TX", "austin, tx"),
        ("Costa Mesa, California, United States", "costa mesa, ca"),
        ("Costa Mesa, CA (OC-00)", "costa mesa, ca"),
        ("San Francisco County, CA", "san francisco, ca"),
        ("San Francisco, CA, San Francisco Office", "san francisco, ca"),
        ("Santa Clara, CA, US", "santa clara, ca"),
        ("Washington, District of Columbia", "washington, dc"),
        ("New York, NY", "new york, ny"),
        ("New York, New York", "new york, ny"),
        ("Washington, DC", "washington, dc"),
        ("New York", "new york"),
        ("Washington", "washington"),
        ("Remote, US", "remote, us"),
        ("Remote (IND)", "remote (ind)"),
        ("San Jose (Costa Rica)", "san jose (costa rica)"),
        ("Tbilisi, Georgia", "tbilisi, ga"),
        ("Atlanta, Georgia", "atlanta, ga"),
        ("Orange County", "orange county"),
        ("County Cork, Ireland", "county cork, ireland"),
        ("Home Office", "home office"),
        # No US state in it: only case- and space-folded.
        ("London, United Kingdom", "london, united kingdom"),
        ("Bengaluru, Karnataka, India", "bengaluru, karnataka, india"),
        ("Toronto, ON, Canada", "toronto, on, canada"),
        ("Paris, France", "paris, france"),
        ("Tokyo, Japan", "tokyo, japan"),
        ("Munich (DE)", "munich (de)"),
        ("Remote Canada", "remote canada"),
    ],
)
def test_every_documented_location_example(raw: str, expected: str) -> None:
    assert canonical_location(raw) == expected


def test_a_non_us_location_is_only_case_and_space_folded() -> None:
    assert canonical_location("  LONDON,   United\tKingdom ") == "london, united kingdom"


def test_canonical_locations_office_alias_rules() -> None:
    assert canonical_locations(["San Francisco, CA", "San Francisco Office"]) == [
        "san francisco, ca"
    ]
    assert canonical_locations(["Seattle, WA", "San Francisco Office"]) == [
        "san francisco office",
        "seattle, wa",
    ]
    assert canonical_locations(["San Francisco Office"]) == ["san francisco office"]


def test_normalized_locations_component_is_the_canonical_list() -> None:
    assert normalized_locations(["Austin, Texas, United States"]) == '["austin, tx"]'
    assert normalized_locations(["Austin, TX", "Austin, TX"]) == '["austin, tx"]'
