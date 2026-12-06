"""Provider HTML fields can have one extra layer of entity escaping."""

from __future__ import annotations

import html
from collections.abc import Callable

import pytest

from boardwatch.providers import (
    ashby,
    eightfold,
    greenhouse,
    lever,
    oraclehcm,
    smartrecruiters,
    workable,
)

BodyParser = Callable[[str], str]
PARSERS: list[tuple[str, BodyParser]] = [
    ("ashby", lambda body: ashby.parse_job({"id": "1", "title": "Role", "descriptionHtml": body}).body_text),
    ("eightfold", lambda body: eightfold.parse_posting(
        "acme.eightfold.ai", {"id": "1", "name": "Role"}, {"jobDescription": body}
    ).body_text),
    ("greenhouse", lambda body: greenhouse.parse_job(
        {"id": "1", "title": "Role", "content": html.escape(body)}
    ).body_text),
    ("lever", lambda body: lever.parse_posting(
        {"id": "1", "text": "Role", "lists": [{"content": body}]}
    ).body_text),
    ("oraclehcm", lambda body: oraclehcm.parse_posting(
        "acme.oraclecloud.test", "external", {"Id": "1", "Title": "Role"},
        {"ExternalDescriptionStr": body},
    ).body_text),
    ("smartrecruiters", lambda body: smartrecruiters.parse_posting(
        {"id": "1", "name": "Role"}, {"jobAd": {"sections": {"jobDescription": {"text": body}}}}
    ).body_text),
    ("workable", lambda body: workable.parse_job(
        {"shortcode": "1", "title": "Role", "description": body}
    ).body_text),
]


@pytest.mark.parametrize("parse", [parse for _, parse in PARSERS], ids=[name for name, _ in PARSERS])
def test_an_escaped_html_field_drops_hidden_markup(parse: BodyParser) -> None:
    body = '<p>Build APIs.</p><div style="display:none">Hidden tag</div>'
    assert parse(html.escape(body)) == "Build APIs."


@pytest.mark.parametrize("parse", [parse for _, parse in PARSERS], ids=[name for name, _ in PARSERS])
def test_an_html_field_keeps_quoted_tags_as_text(parse: BodyParser) -> None:
    assert parse("<p>Use &lt;b&gt; for this example.</p>") == "Use <b> for this example."


@pytest.mark.parametrize("parse", [parse for _, parse in PARSERS], ids=[name for name, _ in PARSERS])
def test_encoded_comparison_is_not_an_html_tag(parse: BodyParser) -> None:
    assert parse("Keep x &lt;y in the allowed range.") == "Keep x <y in the allowed range."
    assert parse("Alert when x &lt;y and z &gt;w.") == "Alert when x <y and z >w."


@pytest.mark.parametrize("parse", [parse for _, parse in PARSERS], ids=[name for name, _ in PARSERS])
def test_custom_markup_keeps_quoted_tags_as_text(parse: BodyParser) -> None:
    assert parse("<code-sample_v2>Use &lt;b&gt; here.</code-sample_v2>") == "Use <b> here."


def test_a_lever_plain_field_remains_plain() -> None:
    raw = {"id": "1", "text": "Role", "descriptionPlain": "Use <b> for this example."}
    assert lever.parse_posting(raw).body_text == "Use <b> for this example."


def test_a_greenhouse_field_with_real_markup_keeps_quoted_tags_as_text() -> None:
    raw = {"id": "1", "title": "Role", "content": "<p>Use &lt;b&gt; for this example.</p>"}
    assert greenhouse.parse_job(raw).body_text == "Use <b> for this example."


def test_a_greenhouse_plain_field_keeps_an_encoded_comparison() -> None:
    raw = {"id": "1", "title": "Role", "content": "Keep x &lt;y in the allowed range."}
    assert greenhouse.parse_job(raw).body_text == "Keep x <y in the allowed range."
    raw["content"] = "Alert when x &lt;y and z &gt;w."
    assert greenhouse.parse_job(raw).body_text == "Alert when x <y and z >w."


def test_escaped_paired_tags_and_void_elements_work_in_fragments() -> None:
    raw = {"id": "1", "title": "Role", "descriptionHtml": "Lead &lt;X-ROW&gt;details&lt;/x-row&gt;"}
    assert ashby.parse_job(raw).body_text == "Lead details"
    raw["descriptionHtml"] = "First&lt;br /&gt;Second"
    assert ashby.parse_job(raw).body_text == "First\nSecond"
