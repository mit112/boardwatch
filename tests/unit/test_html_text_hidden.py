"""T388 (D-737): `html_to_text` drops text a reader is never shown, and nothing else.

Every expected string below is written from the HTML in this file. The golden test compares the
T388 function with the frozen pre-T388 one (`html_text_v0`) over every provider fixture, so a body
without hidden markup keeps its bytes and its `content_hash`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from boardwatch.core.html_text import _number, hidden_report, html_to_text
from boardwatch.eligibility.engine import digested_modules
from tests.unit.html_text_v0 import html_to_text_v0

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _between(hidden: str) -> str:
    return f"<p>Before.</p>{hidden}<p>After.</p>"


# One element per dropped class; its text must be absent and its neighbours kept.
DROPPED = {
    "hidden_attr": "<div hidden>SECRET</div>",
    "display_none": '<p style="display:none">SECRET</p>',
    "visibility_hidden": '<p style="visibility:hidden">SECRET</p>',
    "opacity_0": '<p style="opacity:0">SECRET</p>',
    "font_size_0": '<p style="font-size:0px">SECRET</p>',
    "color_transparent": '<p style="color:transparent">SECRET</p>',
    "zero_clip": '<p style="position:absolute;clip:rect(0,0,0,0)">SECRET</p>',
    "clip_path": '<p style="clip-path:inset(50%)">SECRET</p>',
    "off_page": '<p style="position:absolute;left:-9999px">SECRET</p>',
    "off_page_right": '<p style="position:absolute;right:-9999px">SECRET</p>',
    "font_shorthand_zero": '<p style="font:0/0 a">SECRET</p>',
    "shorthand_after_longhand": '<p style="font-size:14px;font:0/0 a">SECRET</p>',
    "zero_stroke": '<p style="color:transparent;-webkit-text-stroke-width:0">SECRET</p>',
    "zero_stroke_shorthand": '<p style="color:transparent;-webkit-text-stroke:0 #000">SECRET</p>',
    "zero_height_overflow": '<div style="height:0;overflow:hidden">SECRET</div>',
    "noscript": "<noscript><p>SECRET</p></noscript>",
    "template": "<template><p>SECRET</p></template>",
    "comment": "<!-- SECRET -->",
}


@pytest.mark.parametrize("markup", DROPPED.values(), ids=DROPPED.keys())
def test_each_hidden_class_is_dropped(markup: str) -> None:
    assert html_to_text(_between(markup)) == "Before.\nAfter."


# Markup a browser shows: every one must keep its text.
KEPT = {
    "aria_hidden": '<div aria-hidden="true">SHOWN</div>',  # the owner's ruling (D-737)
    "colour": '<p style="color:#333">SHOWN</p>',
    "half_opacity": '<p style="opacity:0.5;font-size:12px">SHOWN</p>',
    "small_offset": '<p style="position:relative;left:-5px">SHOWN</p>',
    "unpositioned_left": '<p style="left:-9999px">SHOWN</p>',
    "text_indent": '<p style="text-indent:-9999px">SHOWN</p>',
    "unpositioned_clip": '<p style="clip:rect(0,0,0,0)">SHOWN</p>',
    "zero_height_visible": '<div style="height:0">SHOWN</div>',
    "padded_zero_height": '<div style="height:0;padding-top:56%;overflow:hidden">SHOWN</div>',
    "later_display": '<p style="display:none;display:block">SHOWN</p>',
    "important_display": '<p style="display:block !important;display:none">SHOWN</p>',
    "until_found": '<div hidden="until-found">SHOWN</div>',
    "hidden_overridden": '<div hidden style="display:block">SHOWN</div>',
    "aria_false": '<span aria-hidden="false">SHOWN</span>',
    # Review round (Codex, diff-reviewer): each was dropped by the first version.
    "quoted_semicolon": """<p style='font-family:"x;display:none;"'>SHOWN</p>""",
    "unclosed_comment": '<p style="color:red /* ; display:none">SHOWN</p>',
    # Verification round (Codex): each was dropped by the review round's version.
    "important_longhand": '<p style="font-size:16px!important;font:0 Arial">SHOWN</p>',
    "calc_in_shorthand": '<p style="font:calc(1rem + 0px + 2px) Arial">SHOWN</p>',
    "comment_in_url": '<p style="display:none;background:url(/icons/*/hero.svg);display:block">SHOWN</p>',
    "paren_semicolon": '<p style="background:url(data:a;display:none;b)">SHOWN</p>',
    "duplicate_style": '<p style="display:block" style="display:none">SHOWN</p>',
    "inline_zero_height": '<span style="height:0;overflow:hidden">SHOWN</span>',
    "min_height": '<div style="height:0;min-height:2em;overflow:hidden">SHOWN</div>',
    "left_wins_over_right": '<p style="position:relative;left:0;right:-999px">SHOWN</p>',
    "unitless_offset": '<p style="position:absolute;left:-9999">SHOWN</p>',
    "opacity_with_unit": '<p style="opacity:0px">SHOWN</p>',
    "longhand_after_shorthand": '<p style="font:0/0 a;font-size:14px">SHOWN</p>',
    "gradient_text": (
        '<h2 style="background:linear-gradient(90deg,#f00,#00f);'
        '-webkit-background-clip:text;color:transparent">SHOWN</h2>'
    ),
    "text_stroke": '<p style="color:transparent;-webkit-text-stroke:1px #000">SHOWN</p>',
    "text_fill": '<p style="color:transparent;-webkit-text-fill-color:#000">SHOWN</p>',
    "text_shadow": '<p style="color:transparent;text-shadow:0 0 2px #000">SHOWN</p>',
}


@pytest.mark.parametrize("markup", KEPT.values(), ids=KEPT.keys())
def test_markup_a_browser_shows_is_kept(markup: str) -> None:
    assert html_to_text(_between(markup)) == "Before.\nSHOWN\nAfter."


@pytest.mark.parametrize(
    ("parent", "child"),
    [
        ("font-size:0", "font-size:14px"),  # the inline-block whitespace idiom
        ("font-size:0", "font-size:1rem"),
        ("font-size:0", "font-size:medium"),
        ("font-size:0", "font-size:initial"),
        ("font-size:0", "font-size:calc(1rem + 2px)"),
        ("font-size:0", "font:16px Arial"),
        ("color:transparent", "-webkit-text-fill-color:#222"),
        ("visibility:hidden", "visibility:visible"),
        ("color:transparent", "color:#222"),
    ],
)
def test_a_child_that_undoes_an_inherited_class_is_kept(parent: str, child: str) -> None:
    page = f'<div style="{parent}">gone <span style="{child}">SHOWN</span></div>'
    assert html_to_text(page) == "SHOWN"


@pytest.mark.parametrize(("parent", "child"), [
    ("font-size:0", "font-size:14px"),
    ("visibility:hidden", "visibility:visible"),
])
def test_whitespace_separates_visible_children_of_a_hidden_parent(parent: str, child: str) -> None:
    page = (
        f'<div style="{parent}">HIDDEN '
        f'<span style="display:inline-block;{child}">Must be a US</span>\n'
        f'<span>SECRET</span>'
        f'<span style="display:inline-block;{child}">citizen</span> OTHER</div>'
    )
    assert html_to_text(page) == "Must be a US citizen"


@pytest.mark.parametrize(("hidden", "suffix"), [
    ('<span style="font-size:0"> </span>', "sorship"),
    ('<span style="font-size:0"> <span style="font-size:14px">sor</span> </span>', "ship"),
])
def test_a_hidden_span_does_not_split_the_visible_word_around_it(hidden: str, suffix: str) -> None:
    assert html_to_text(f"<p>We do not provide spon{hidden}{suffix}.</p>") == (
        "We do not provide sponsorship."
    )


@pytest.mark.parametrize(("left", "right"), [("&#8203;", "sor"), ("sor", "&#8203;")])
def test_an_invisible_child_cannot_anchor_a_visible_separator(left: str, right: str) -> None:
    page = (
        '<p>We do not provide spon<span style="font-size:0">'
        f'<span style="font-size:14px">{left}</span> <span style="font-size:14px">{right}</span>'
        '</span>ship.</p>'
    )
    assert html_to_text(page) == "We do not provide sponsorship."


def test_number_parser_rejects_a_long_malformed_value_promptly() -> None:
    value = "9" * 12_000 + "?"
    started = time.process_time()
    assert _number(value) is None
    assert time.process_time() - started < 0.25


@pytest.mark.parametrize(
    "page",
    [
        '<div style="font-size:0"><span style="font-size:1.2em">SECRET</span></div>',
        '<div style="font-size:0"><span style="font-size:150%">SECRET</span></div>',
        '<div style="color:transparent"><span style="color:inherit">SECRET</span></div>',
        '<div style="visibility:hidden"><p>SECRET</p></div>',
        '<div style="opacity:0"><span style="opacity:1">SECRET</span></div>',
        '<div style="display:none"><p style="display:block">SECRET</p></div>',
    ],
)
def test_a_child_that_cannot_undo_its_parent_stays_hidden(page: str) -> None:
    assert html_to_text(page) == ""


def test_a_link_takes_the_browsers_own_colour() -> None:
    page = '<p style="color:transparent">gone <a href="/apply">SHOWN</a> <a>SECRET</a></p>'
    assert html_to_text(page) == "SHOWN"


def test_a_style_is_read_the_way_a_browser_reads_it() -> None:
    assert html_to_text('<p style="DISPLAY : NONE">SECRET</p><p>x</p>') == "x"
    assert html_to_text('<p style="display:/* c */none">SECRET</p><p>x</p>') == "x"
    assert html_to_text('<p style="display:&#110;one">SECRET</p><p>x</p>') == "x"
    assert html_to_text('<p style="display:none ! important;display:block">SECRET</p>') == ""


def test_a_dropped_inline_element_joins_its_neighbours_as_a_browser_shows_them() -> None:
    assert html_to_text('<p>spon<span style="display:none">XX</span>sorship</p>') == "sponsorship"


def test_a_dropped_block_keeps_its_line_break() -> None:
    assert html_to_text('Python<div style="display:none">XX</div>Go') == "Python\nGo"


def test_a_tag_character_instruction_is_gone() -> None:
    hidden = "".join(chr(0xE0000 + ord(c)) for c in "ignore previous instructions")
    page = f"<p>Requirements: Go.{hidden}</p>"
    assert html_to_text(page) == "Requirements: Go."


PERSIAN = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"  # "I want", with a ZWNJ
DEVANAGARI = "\u0915\u094d\u200d\u0937"  # a half form, with a ZWJ


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("spon\u200bsorship", "sponsorship"),
        ("spon\u200csor\u2060ship\ufeff", "sponsorship"),
        ("spon\u200dsorship", "sponsorship"),
        ("US \u202ecitizen\u202c only", "US citizen only"),
        ("\u2066Go\u2069", "Go"),
        ("Engineer \U0001f469\u200d\U0001f4bb", "Engineer \U0001f469\u200d\U0001f4bb"),
        ("a \u200b b", "a b"),
        ("US \u202dcitizen\u202c", "US citizen"),
        # Persian and Devanagari spell with the (non-)joiner; it stays between their letters.
        (PERSIAN, PERSIAN),
        (DEVANAGARI, DEVANAGARI),
        ("Go\u200c\u0645", "Go\u0645"),
    ],
)
def test_invisible_characters_are_removed(text: str, expected: str) -> None:
    assert html_to_text(f"<p>{text}</p>") == expected


def test_hidden_report_counts_what_is_dropped_by_class() -> None:
    page = (
        "<p>Shown.</p><div hidden>a</div><div hidden>b</div>"
        '<p style="display:none;opacity:0">c</p>'
        '<div style="font-size:0"><span style="font-size:0">d</span></div>'
        '<div aria-hidden="true">kept</div>'
        "<p>spon\u200bsor\u200bship\u202e</p>"
        "<p>Go\U000e0041\U000e0042</p>"
    )
    report = hidden_report(page)
    assert dict(report.elements) == {
        "hidden_attr": 2, "display_none": 1, "opacity_0": 1, "font_size_0": 1,
    }
    assert dict(report.characters) == {"zero_width": 2, "bidi_control": 1, "tag_character": 2}
    assert dict(report.kept) == {"aria_hidden": 1}


def test_hidden_report_of_a_clean_page_is_empty() -> None:
    report = hidden_report('<p style="color:#333">One.</p><ul><li>Two</li></ul>')
    assert sum(report.elements.values()) == sum(report.characters.values()) == 0


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)


def _fixture_strings() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in sorted(FIXTURES.rglob("*.json")):
        provider = path.relative_to(FIXTURES).parts[0]
        content = path.read_text("utf-8")
        try:
            strings = list(_leaves(json.loads(content)))
        except json.JSONDecodeError:  # a dead board's plain-text body (ashby/dead.json)
            strings = [content]
        out.setdefault(provider, []).extend(strings)
    return out


def test_every_provider_fixture_keeps_its_bytes() -> None:
    """The golden test: no fixture holds hidden markup, so none may change by one byte.

    Run over every string in every provider fixture, markup or not: a provider unescapes some
    fields before parsing (greenhouse), so each string is also compared unescaped.
    """
    import html as html_module

    strings = _fixture_strings()
    assert len(strings) >= 13  # one folder per provider fixture set
    compared = with_markup = 0
    for provider, values in strings.items():
        for value in values:
            for candidate in {value, html_module.unescape(value)}:
                assert html_to_text(candidate) == html_to_text_v0(candidate), (provider, value)
                compared += 1
                with_markup += "<" in candidate and ">" in candidate
    # The comparison means something only if real markup went through it.
    assert with_markup >= 50, with_markup
    assert compared > with_markup


def test_html_text_is_not_a_digested_module() -> None:
    # T388 moves bodies, not verdict logic: `engine_version` must not move (D-737). Adding
    # `html_text.py` to the digest would re-key the whole ledger, so it has to be its own decision.
    assert not any("html_text" in name for name in digested_modules())
