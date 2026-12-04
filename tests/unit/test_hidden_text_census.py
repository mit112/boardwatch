"""T387: the hidden-text census counts each hidden class once, and nothing in a clean body.

The null control comes first: a synthetic body with one known hidden span of each class must be
counted exactly once per class, and a clean body with look-alike markup must count nothing. The
store test runs the whole apparatus against a synthetic store whose answer is known, so a
misconfigured read (wrong provider filter, wrong version, wrong span offsets) reads differently.
Every expected value below is written from the HTML and spans in this file, not from the tool.

T387 measured bodies `html_to_text` made before T388 dropped hidden text, so these tests build
bodies, and run the census, with that function (`html_text_v0`). The last test runs the census
with the T388 function: every class it drops must then reach no body (D-737).
"""

from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Connection, insert

from boardwatch.core.html_text import html_to_text as html_to_text_t388
from boardwatch.core.html_text import style_classes
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.ledger_queries import record_disposition
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import (
    companies,
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_requirements,
    jobs,
    posting_versions,
)
from tests.unit.html_text_v0 import html_to_text_v0 as html_to_text
from tools import hidden_text_census
from tools.hidden_text_census import (
    HIDDEN_CLASSES,
    census_posting,
    hidden_spans,
    run,
    scan_html,
    unicode_counts,
)


@pytest.fixture(autouse=True)
def _census_reads_the_pre_t388_function(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hidden_text_census, "html_to_text", html_to_text)


# One known hidden span per class, each with its own text, between two visible paragraphs.
NULL_CONTROL = (
    "<p>Visible intro.</p>"
    "<div hidden>T01 hidden attribute</div>"
    '<span aria-hidden="true">T02 aria hidden</span>'
    '<p style="display:none">T03 display none</p>'
    '<p style="visibility:hidden">T04 visibility hidden</p>'
    '<p style="opacity:0">T05 opacity zero</p>'
    '<p style="font-size:0px">T06 font size zero</p>'
    '<p style="color:transparent">T07 transparent</p>'
    '<p style="position:absolute;clip:rect(0,0,0,0)">T08 zero clip</p>'
    '<p style="position:absolute;left:-9999px">T09 off page</p>'
    '<div style="height:0;overflow:hidden">T10 zero height</div>'
    "<noscript>T11 noscript</noscript>"
    "<template><p>T12 template</p></template>"
    "<!-- T13 comment -->"
    "<p>Visible outro.</p>"
)
NULL_TEXTS = {
    "hidden_attr": "T01 hidden attribute",
    "aria_hidden": "T02 aria hidden",
    "display_none": "T03 display none",
    "visibility_hidden": "T04 visibility hidden",
    "opacity_0": "T05 opacity zero",
    "font_size_0": "T06 font size zero",
    "color_transparent": "T07 transparent",
    "zero_clip": "T08 zero clip",
    "off_page": "T09 off page",
    "zero_height_overflow": "T10 zero height",
    "noscript": "T11 noscript",
    "template": "T12 template",
    "comment": "T13 comment",
}

# Look-alike markup a reader does see: every element here must be kept.
CLEAN = (
    '<p style="color:#333">Kept one.</p>'
    '<span aria-hidden="false">Kept two.</span>'
    '<p style="opacity:0.5;font-size:12px">Kept three.</p>'
    '<p style="position:relative;left:-5px">Kept four.</p>'
    '<div style="height:0">Kept five.</div>'
    '<div style="display:block">Kept six.</div>'
    '<p style="visibility:visible">Kept seven.</p>'
    '<p style="clip:rect(1px,1px,1px,1px)">Kept eight.</p>'
)


def test_the_null_control_counts_each_class_exactly_once() -> None:
    excerpts, visible = scan_html(NULL_CONTROL)
    assert sorted(NULL_TEXTS) == sorted(HIDDEN_CLASSES)
    assert len(excerpts) == len(HIDDEN_CLASSES)
    assert {e.classes: e.text for e in excerpts} == {(c,): t for c, t in NULL_TEXTS.items()}
    assert visible == "Visible intro. Visible outro."


def test_a_clean_body_counts_nothing_and_keeps_every_styled_element() -> None:
    excerpts, visible = scan_html(CLEAN)
    assert excerpts == []
    words = ("one", "two", "three", "four", "five", "six", "seven", "eight")
    assert visible == " ".join(f"Kept {w}." for w in words)


@pytest.mark.parametrize(
    ("style", "expected"),
    [
        ("display:none;display:block", set()),  # the last declaration wins
        ("display:block;display:none", {"display_none"}),
        ("DISPLAY : NONE", {"display_none"}),  # case-insensitive
        ("display:/* a comment */none", {"display_none"}),  # CSS comments removed
        ("display:none !important", {"display_none"}),
        ("visibility:collapse", {"visibility_hidden"}),
        ("opacity:.0", {"opacity_0"}),
        ("opacity:0%", {"opacity_0"}),
        ("font-size:0em", {"font_size_0"}),
        ("position:absolute; clip: rect(0 0 0 0)", {"zero_clip"}),
        ("clip-path: inset(50%)", {"zero_clip"}),
        ("position:fixed; top:-9999px", {"off_page"}),
        ("max-height:0; overflow-y: hidden", {"zero_height_overflow"}),
        ("height:0;overflow:visible", set()),
        ("left:-20px", set()),
        ("display:none;opacity:0", {"display_none", "opacity_0"}),
    ],
)
def test_style_reads_the_way_a_browser_does(style: str, expected: set[str]) -> None:
    assert style_classes(style) == frozenset(expected)


def test_a_style_entity_is_decoded_before_it_is_read() -> None:
    excerpts, _ = scan_html('<p style="display:&#110;one">Encoded.</p>')
    assert [(e.classes, e.text) for e in excerpts] == [(("display_none",), "Encoded.")]


def test_a_nested_hidden_element_is_counted_once_by_its_outermost_class() -> None:
    excerpts, visible = scan_html(
        '<p>Seen.</p><div hidden><p style="display:none">inner</p> outer</div>'
    )
    assert [(e.classes, e.text) for e in excerpts] == [(("hidden_attr",), "inner outer")]
    assert visible == "Seen."


def test_one_element_with_two_classes_is_one_excerpt_carrying_both() -> None:
    excerpts, _ = scan_html('<div hidden aria-hidden="true">Both.</div>')
    assert [(e.classes, e.text) for e in excerpts] == [(("hidden_attr", "aria_hidden"), "Both.")]


def test_a_hidden_element_without_text_is_not_an_excerpt() -> None:
    assert scan_html('<p>Seen.</p><span aria-hidden="true"> </span><!-- -->')[0] == []


def test_unicode_counts_name_each_class_and_spare_an_emoji_joiner() -> None:
    text = (
        "Py​thon, ‮evil‬, ta\U000e0069\U000e0067g, "
        "\U0001f469‍\U0001f4bb and ​."
    )
    assert unicode_counts(text) == {
        "zero_width_in_word": 1,
        "bidi_control": 2,
        "tag_character": 2,
    }
    assert unicode_counts("Plain text, no controls.") == {
        "zero_width_in_word": 0,
        "bidi_control": 0,
        "tag_character": 0,
    }


def test_a_posting_counts_raw_classes_and_only_the_ones_its_body_carries() -> None:
    # Greenhouse stores its content entity-escaped; the body is what the provider made of it.
    content = html.escape(NULL_CONTROL)
    body = html_to_text(html.unescape(content))
    census = census_posting({"content": content, "title": "Engineer"}, body)
    assert census.has_html
    assert census.raw_classes == frozenset(HIDDEN_CLASSES)
    # `html_to_text` never emits a comment, so a comment is in the markup and not in the body.
    assert census.reach_classes == frozenset(HIDDEN_CLASSES) - {"comment"}


def test_a_leaf_the_body_was_not_made_from_does_not_reach_it() -> None:
    used = "<p>Used.</p><div hidden>secret</div>"
    raw = {"descriptionHtml": used, "other": "<p>Other.</p><div hidden>unused leaf</div>"}
    census = census_posting(raw, html_to_text(used))
    assert census.raw_classes == {"hidden_attr"}
    assert [e.text for e in census.reach_excerpts] == ["secret"]


def test_a_comment_that_repeats_visible_text_does_not_reach_the_body() -> None:
    # A substring test alone would read this comment as reaching the body: its text is there.
    page = "<p>Dup text.</p><!-- Dup text. -->"
    census = census_posting({"description": page}, html_to_text(page))
    assert census.raw_classes == {"comment"}
    assert census.reach_classes == frozenset()


def test_a_posting_without_markup_has_no_html() -> None:
    census = census_posting({"descriptionPlain": "Plain words.", "n": 3}, "Plain words.")
    assert not census.has_html
    assert census.raw_classes == frozenset()


HIDDEN_QUOTE = "Hidden: US citizenship required."
VISIBLE_QUOTE = "Visible: 2 years of experience."
SPAN_PAGE = (
    f"<p>{VISIBLE_QUOTE}</p>"
    f'<div style="display:none">{HIDDEN_QUOTE}</div>'
    "<p>Same words.</p><div hidden>Same words.</div>"
)


def _span(body: str, quote: str, start: int = 0) -> tuple[int, int]:
    at = body.index(quote, start)
    return (at, at + len(quote))


def test_only_a_span_quoting_text_no_reader_sees_is_hidden() -> None:
    body = html_to_text(SPAN_PAGE)
    census = census_posting({"description": SPAN_PAGE}, body)
    hidden = _span(body, HIDDEN_QUOTE)
    visible = _span(body, VISIBLE_QUOTE)
    first_same = _span(body, "Same words.")
    # The hidden copy of "Same words." is the second one; the same sentence is also shown.
    second_same = _span(body, "Same words.", first_same[1])
    spans = [hidden, visible, first_same, second_same]
    assert hidden_spans(body, spans, census) == [hidden]


# --- The whole apparatus against a synthetic store -------------------------------------------

NOW = datetime(2026, 12, 3, 12, 0, 0)


def _company(conn: Connection, provider: str) -> int:
    return int(
        conn.execute(
            insert(companies).values(
                name=f"{provider} co", provider=provider, slug=provider, source="registry",
                watched=True,
            )
        ).inserted_primary_key[0]
    )


def _posting(
    conn: Connection,
    company: int,
    key: str,
    page: str,
    quotes: list[tuple[str, str]],
    *,
    status: str = "open",
    built: bool = False,
) -> None:
    body = html_to_text(page)
    job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    posting = insert_posting(
        conn, company_id=company, job_id=job, provider_posting_id=key, title="Engineer",
        normalized_title="engineer", locations_json=[], remote_policy="unknown",
        first_seen_at=NOW, last_seen_at=NOW, status=status, consecutive_missing=0,
        content_hash=f"hash-{key}", body_text=body, raw_json={"descriptionHtml": page},
    )
    # An older version first, whose body puts the quotes at other offsets: only the current
    # version's spans may be read against the current body.
    for at, text in ((datetime(2026, 11, 1), "Older preamble. " + body), (NOW, body)):
        version = int(
            conn.execute(
                insert(posting_versions).values(
                    posting_id=posting, content_hash=f"v-{key}-{at.isoformat()}",
                    body_text=text, captured_at=at, capture_reason="new",
                )
            ).inserted_primary_key[0]
        )
        input_id = int(
            conn.execute(
                insert(eligibility_inputs).values(
                    posting_version_id=version, profile_hash="p", rules_hash="r",
                    input_fingerprint=f"fp-{version}", created_at=at,
                )
            ).inserted_primary_key[0]
        )
        evaluation = int(
            conn.execute(
                insert(eligibility_evaluations).values(
                    input_id=input_id, engine_kind="deterministic", engine_version="det:test",
                    verdict="ineligible", created_at=at,
                )
            ).inserted_primary_key[0]
        )
        for ordinal, (quote, disposition) in enumerate(quotes):
            conn.execute(
                insert(eligibility_requirements).values(
                    evaluation_id=evaluation, ordinal=ordinal, rule_id="work_auth:x",
                    requiredness="required", requirement_text=quote,
                    jd_locator_json={"field": "body_text", "span": list(_span(text, quote))},
                    disposition=disposition,
                )
            )
    if built:
        record_disposition(
            conn, job, disposition="built", reason="lead_built", policy_version="p1", now=NOW
        )


def test_the_store_census_reads_the_synthetic_answer(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    engine = get_engine(data_dir)
    ensure_schema(engine)
    hidden_page = f"<p>{VISIBLE_QUOTE}</p><div hidden>{HIDDEN_QUOTE}</div>"
    clean_page = f"<p>{VISIBLE_QUOTE}</p><p>{HIDDEN_QUOTE}</p>"
    quotes = [(VISIBLE_QUOTE, "met"), (HIDDEN_QUOTE, "unmet")]
    with engine.begin() as conn:
        greenhouse = _company(conn, "greenhouse")
        _posting(conn, greenhouse, "a", hidden_page, quotes, built=True)
        _posting(conn, greenhouse, "b", clean_page, quotes)
        _posting(conn, greenhouse, "c", hidden_page, quotes, status="closed")
        # A provider outside the HTML list is not read, however hidden its markup.
        _posting(conn, _company(conn, "linkedin"), "d", hidden_page, quotes)
    engine.dispose()

    report = run(data_dir, workers=1, batch=1, seed=387, sample=40)

    gh = report["providers"]["greenhouse"]
    assert gh["postings"] == 2
    assert gh["with_html"] == 2
    assert gh["raw:hidden_attr"] == 1
    assert gh["reach:hidden_attr"] == 1
    assert gh["reach:any"] == 1
    assert gh.get("reach:display_none", 0) == 0
    # Spans are read only on postings whose body carries hidden text: posting a's two.
    assert gh["spans"] == 2
    assert gh["spans_hidden"] == 1
    assert gh["spans_hidden_unmet"] == 1
    assert gh["delivered_spans"] == 2
    assert gh["delivered_spans_hidden"] == 1
    assert "linkedin" not in report["providers"]
    assert [s["text"] for s in report["sample"]] == [HIDDEN_QUOTE]
    assert [s["quote"] for s in report["hidden_spans"]] == [HIDDEN_QUOTE]


def test_after_t388_no_dropped_class_reaches_a_body(monkeypatch: pytest.MonkeyPatch) -> None:
    # The census's own reach check, run with the production function: the body it makes and
    # the text it emits both lose every dropped class, and keep `aria-hidden` (D-737).
    monkeypatch.setattr(hidden_text_census, "html_to_text", html_to_text_t388)
    census = census_posting({"descriptionHtml": NULL_CONTROL}, html_to_text_t388(NULL_CONTROL))
    assert census.raw_classes == frozenset(HIDDEN_CLASSES)
    assert census.reach_classes == {"aria_hidden"}
