"""Line readers must not invent line breaks: splitlines() also cuts at
U+2028, U+2029, U+0085, VT, FF and RS/GS/FS, which JSON dumps only escapes
at the default ensure_ascii=True. Raw files carrying those characters
inside a record are the defect cases pinned as xfail below.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.detect import detect, qualifications_span
from boardwatch.eligibility.oracle import read_worksheet
from boardwatch.eligibility.scoring import LabeledSetError, load_labeled_set
from boardwatch.lanes.common_crawl import Block, enumerate_slugs
from boardwatch.lanes.jobapps import strip_header
from boardwatch.lanes.quality import (
    assess_body,
    count_section_markers,
    count_wall_markers,
    declared_role_line,
    meets_body_floor,
)
from boardwatch.store.application_history import MalformedReason, parse_history
from boardwatch.store.jobapps_history import read_jobapps_dir

# Characters splitlines() treats as breaks, raw in a text file.
BREAK_CHARS = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r"]
# The subset json.dumps leaves raw even with ensure_ascii=False.
RAW_JSON_BREAKS = BREAK_CHARS[:3]
# Specials that are not breaks; they travel raw in files under either setting.
NONBREAK_SPECIALS = ["\xa0", "\u200b", "\ufeff", "\u0301", "\U0001f600", "\x00"]
ALL_SPECIALS = [*BREAK_CHARS, *NONBREAK_SPECIALS, "\n"]

CATALOG = load_rules(Path("/nonexistent"))
ALL_FAMILIES = frozenset(family.id for family in CATALOG.families)


def _write_jsonl(path: Path, rows: list[dict[str, Any]], *, ensure_ascii: bool) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=ensure_ascii) + "\n" for row in rows),
        encoding="utf-8",
    )


# --- worksheet and labeled set (oracle.read_worksheet, scoring.load_labeled_set) ---
#
# The product writer is eligibility_cmd's apply pass: json.dumps(row) with the
# default ensure_ascii=True, which escapes every special above, so those
# round-trips pass. ensure_ascii=False leaves U+2028/U+2029/U+0085 raw.


def test_worksheet_reads_back_every_row_via_the_product_writer(tmp_path: Path) -> None:
    rows = [
        {"label": f"row-{i}", "body_text": f"alpha{ch}beta", "expected_verdict": None}
        for i, ch in enumerate(ALL_SPECIALS)
    ]
    path = tmp_path / "candidates.jsonl"
    _write_jsonl(path, rows, ensure_ascii=True)
    read = read_worksheet(path)
    assert len(read) == len(ALL_SPECIALS)
    assert [row["body_text"] for row in read] == [row["body_text"] for row in rows]


def test_labeled_set_reads_back_every_case_via_the_product_writer(tmp_path: Path) -> None:
    rows = [
        {
            "label": f"case-{i}",
            "body_text": f"alpha{ch}beta",
            "facts": {},
            "expected_verdict": "eligible",
        }
        for i, ch in enumerate(ALL_SPECIALS)
    ]
    _write_jsonl(tmp_path / "labels.jsonl", rows, ensure_ascii=True)
    cases = load_labeled_set(tmp_path)
    assert [case.label for case in cases] == [row["label"] for row in rows]
    assert [case.body_text for case in cases] == [row["body_text"] for row in rows]


@pytest.mark.parametrize("ch", RAW_JSON_BREAKS, ids=[repr(c) for c in RAW_JSON_BREAKS])
@pytest.mark.xfail(
    strict=True,
    reason="splitlines() cuts a raw U+2028/U+2029/U+0085 inside body_text, so one "
    "worksheet row becomes two fragments and json.loads raises instead of "
    "returning every row as read_worksheet's docstring promises",
)
def test_worksheet_survives_a_raw_line_separator(tmp_path: Path, ch: str) -> None:
    rows = [
        {"label": "one", "body_text": f"x{ch}y", "expected_verdict": None},
        {"label": "two", "body_text": "plain", "expected_verdict": None},
    ]
    path = tmp_path / "candidates.jsonl"
    _write_jsonl(path, rows, ensure_ascii=False)
    read = read_worksheet(path)
    assert [row["label"] for row in read] == ["one", "two"]
    assert [row["body_text"] for row in read] == [f"x{ch}y", "plain"]


@pytest.mark.parametrize("ch", RAW_JSON_BREAKS, ids=[repr(c) for c in RAW_JSON_BREAKS])
@pytest.mark.xfail(
    strict=True,
    reason="splitlines() cuts a raw U+2028/U+2029/U+0085 inside body_text, so one "
    "JSONL case becomes two lines and load_labeled_set raises 'not valid JSON' "
    "instead of reading each non-blank line as one case",
)
def test_labeled_set_survives_a_raw_line_separator(tmp_path: Path, ch: str) -> None:
    rows = [
        {"label": "one", "body_text": f"x{ch}y", "facts": {}, "expected_verdict": "eligible"},
        {"label": "two", "body_text": "plain", "facts": {}, "expected_verdict": "eligible"},
    ]
    _write_jsonl(tmp_path / "labels.jsonl", rows, ensure_ascii=False)
    cases = load_labeled_set(tmp_path)
    assert [case.body_text for case in cases] == [f"x{ch}y", "plain"]


def test_a_malformed_worksheet_line_raises(tmp_path: Path) -> None:
    good = {"label": "one", "body_text": "x", "expected_verdict": None}
    path = tmp_path / "candidates.jsonl"
    path.write_text(
        json.dumps(good) + "\nnot json\n" + json.dumps(good) + "\n", encoding="utf-8"
    )
    with pytest.raises(json.JSONDecodeError):
        read_worksheet(path)


def test_a_malformed_labeled_line_reports_its_line_number(tmp_path: Path) -> None:
    good = {"label": "one", "body_text": "x", "facts": {}, "expected_verdict": "eligible"}
    (tmp_path / "labels.jsonl").write_text(
        json.dumps(good) + "\nnot json\n" + json.dumps(good) + "\n", encoding="utf-8"
    )
    with pytest.raises(LabeledSetError) as excinfo:
        load_labeled_set(tmp_path)
    assert str(excinfo.value).startswith("labels.jsonl:2: not valid JSON")


# --- application history (parse_history) ---


def test_history_jsonl_reads_back_every_row(tmp_path: Path) -> None:
    rows = [
        {"company": f"Acme{ch}Inc", "title": "SWE", "url": f"https://x.test/{i}"}
        for i, ch in enumerate(ALL_SPECIALS)
    ]
    path = tmp_path / "history.jsonl"
    _write_jsonl(path, rows, ensure_ascii=True)
    read, malformed = parse_history(path)
    assert malformed == []
    assert [row.company for row in read] == [row["company"] for row in rows]
    assert [row.line_no for row in read] == list(range(1, len(rows) + 1))


@pytest.mark.parametrize("ch", RAW_JSON_BREAKS, ids=[repr(c) for c in RAW_JSON_BREAKS])
@pytest.mark.xfail(
    strict=True,
    reason="splitlines() cuts a raw U+2028/U+2029/U+0085 inside company, so one "
    "JSONL row becomes two BAD_JSON malformed rows and the neighbour's line_no "
    "shifts, against the one-row-in-one-bucket contract",
)
def test_history_jsonl_survives_a_raw_line_separator(tmp_path: Path, ch: str) -> None:
    rows = [
        {"company": f"Acme{ch}Inc", "title": "SWE", "url": "https://x.test/1"},
        {"company": "Beta", "title": "PM", "url": "https://x.test/2"},
    ]
    path = tmp_path / "history.jsonl"
    _write_jsonl(path, rows, ensure_ascii=False)
    read, malformed = parse_history(path)
    assert malformed == []
    assert [(row.line_no, row.company) for row in read] == [
        (1, f"Acme{ch}Inc"),
        (2, "Beta"),
    ]


def test_a_bad_history_line_is_reported_and_keeps_its_neighbours(tmp_path: Path) -> None:
    path = tmp_path / "history.jsonl"
    path.write_text(
        '{"url":"https://x.test/1"}\nnot json\n{"url":"https://x.test/2"}\n', encoding="utf-8"
    )
    read, malformed = parse_history(path)
    assert [(row.line_no, row.url) for row in read] == [
        (1, "https://x.test/1"),
        (3, "https://x.test/2"),
    ]
    assert [(bad.line_no, bad.reason) for bad in malformed] == [(2, MalformedReason.BAD_JSON)]


def test_history_csv_quoted_fields_keep_specials_and_line_numbers(tmp_path: Path) -> None:
    path = tmp_path / "history.csv"
    path.write_text(
        'company,title,url\n"Acme\u2028Inc",SWE,https://x.test/1\n'
        '"Beta\nCo",PM,https://x.test/2\nGamma,Dev,https://x.test/3\n',
        encoding="utf-8",
    )
    read, malformed = parse_history(path)
    assert malformed == []
    assert [(row.line_no, row.company) for row in read] == [
        (2, "Acme\u2028Inc"),
        (4, "Beta\nCo"),
        (5, "Gamma"),
    ]


# --- Common Crawl enumeration (enumerate_slugs) ---
#
# The writer is Common Crawl's own SURT index files: no escaping exists there.

_ASHBY = "com,ashbyhq,jobs)/"
_A = Block("cdx-00000.gz", 0, 10)
_B = Block("cdx-00000.gz", 10, 20)
_CLUSTER = [
    f"com,aardvark)/ 20261001000000\t{_A.cdx_file}\t{_A.offset}\t{_A.length}\t1\n",
    f"{_ASHBY}alpha/1 20261001000000\t{_B.cdx_file}\t{_B.offset}\t{_B.length}\t1\n",
]


class _FakeSource:
    def __init__(self, blocks: dict[Block, bytes]) -> None:
        self._blocks = blocks

    def newest_collection(self) -> str:
        return "CC-TEST"

    def cluster_lines(self, collection: str) -> Iterator[str]:
        yield from _CLUSTER

    def block(self, collection: str, block: Block) -> bytes:
        return self._blocks[block]


def _gz(text: str) -> bytes:
    return gzip.compress(text.encode())


@pytest.mark.parametrize("ch", BREAK_CHARS, ids=[repr(c) for c in BREAK_CHARS])
def test_enumeration_keeps_a_slug_when_a_break_follows_the_key(ch: str) -> None:
    source = _FakeSource(
        {
            _A: _gz(f"{_ASHBY}Acme/1 2026{ch}tail\n"),
            _B: _gz(f"{_ASHBY}Beta/1 2026 {{}}\n"),
        }
    )
    found = enumerate_slugs(source, "CC-TEST", ["ashby"])
    assert found.slugs == {"ashby": ("acme", "beta")}
    assert (found.blocks_read, found.blocks_failed) == (2, 0)


# --- job-apps folder history (_read_header via read_jobapps_dir) ---
#
# job-apps writes job_description.txt as plain text; nothing escapes it.


@pytest.mark.parametrize("ch", NONBREAK_SPECIALS, ids=[repr(c) for c in NONBREAK_SPECIALS])
def test_jobapps_header_keeps_nonbreak_specials(tmp_path: Path, ch: str) -> None:
    root = tmp_path / "_applied"
    folder = root / "a1"
    folder.mkdir(parents=True)
    (folder / "job_description.txt").write_text(
        f"Company: Acme{ch}Inc\nRole: SWE\nURL: https://x.test/1\n\nbody\n", encoding="utf-8"
    )
    read, malformed = read_jobapps_dir(root)
    assert malformed == []
    assert [(row.company, row.title, row.url) for row in read] == [
        (f"Acme{ch}Inc", "SWE", "https://x.test/1")
    ]


@pytest.mark.parametrize("ch", RAW_JSON_BREAKS, ids=[repr(c) for c in RAW_JSON_BREAKS])
@pytest.mark.xfail(
    strict=True,
    reason="splitlines() cuts the header value at a raw break, so Company reads "
    "only up to the break instead of the full value",
)
def test_jobapps_header_value_survives_a_break(tmp_path: Path, ch: str) -> None:
    root = tmp_path / "_applied"
    folder = root / "a1"
    folder.mkdir(parents=True)
    (folder / "job_description.txt").write_text(
        f"Company: Acme{ch}Inc\nRole: SWE\nURL: https://x.test/1\n\nbody\n", encoding="utf-8"
    )
    read, malformed = read_jobapps_dir(root)
    assert malformed == []
    assert [row.company for row in read] == [f"Acme{ch}Inc"]


def test_a_folder_with_no_key_does_not_lose_its_neighbours(tmp_path: Path) -> None:
    root = tmp_path / "_applied"
    for name, header in [
        ("a-good", "Company: Acme\nRole: SWE\nURL: https://x.test/1\n"),
        ("b-bad", "just the body, no header at all\n"),
        ("c-good", "Company: Gamma\nRole: Dev\nURL: https://x.test/3\n"),
    ]:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "job_description.txt").write_text(header, encoding="utf-8")
    read, malformed = read_jobapps_dir(root)
    assert [(row.line_no, row.company, row.title, row.url) for row in read] == [
        (1, "Acme", "SWE", "https://x.test/1"),
        (3, "Gamma", "Dev", "https://x.test/3"),
    ]
    assert [(bad.line_no, bad.reason) for bad in malformed] == [(2, MalformedReason.NO_KEY)]


# --- quality counts (lanes/quality.py) ---

_JD_LINE = "Responsibilities and duties for the role include building reliable systems. "


def test_marker_counts_are_distinct() -> None:
    assert (
        count_section_markers("Responsibilities and qualifications and benefits") == 3
    )
    assert count_wall_markers("sign in sign in log in") == 2
    assert count_wall_markers("Sign in. Sign in. Sign in.") == 1


def test_body_floor_needs_eight_lines() -> None:
    seven = "\n".join([_JD_LINE] * 7)
    eight = "\n".join([_JD_LINE] * 8)
    assert meets_body_floor(seven) is False
    assert meets_body_floor(eight) is True


def test_declared_role_line_reads_the_first_nonblank_line() -> None:
    assert declared_role_line("Software Engineer\nBody text.") == "Software Engineer"
    assert declared_role_line("\n\nSoftware Engineer\nBody") == "Software Engineer"
    assert declared_role_line("x" * 121 + "\nBody") is None
    assert declared_role_line("") is None


def test_assess_body_rejects_a_short_body_with_its_counts() -> None:
    text, rejection = assess_body("<p>hi</p>", title="Software Engineer")
    assert text == "hi"
    assert rejection is not None
    assert rejection.outcome == "rejected_quality_gate"
    assert rejection.reason == "below the floor: 2 chars, 0 section markers, 1 lines"


_QUALITY_TOKENS = [
    "Responsibilities",
    "qualifications",
    "benefits",
    "sign in",
    "log in",
    "build systems",
    " ",
    "\n",
    *ALL_SPECIALS,
]
_quality_texts = st.builds(
    "".join, st.lists(st.sampled_from(_QUALITY_TOKENS), min_size=1, max_size=12)
)


def test_trailing_newlines_do_not_change_the_floor() -> None:
    seven = "\n".join([_JD_LINE] * 7)
    eight = "\n".join([_JD_LINE] * 8)
    assert meets_body_floor(seven + "\n\n\n") is False
    assert meets_body_floor(eight + "\n\n\n") is True
    assert declared_role_line("Software Engineer\n\n\n") == "Software Engineer"


@given(text=_quality_texts, extra=st.integers(min_value=0, max_value=5))
@example(text="Responsibilities\n", extra=3)
def test_quality_counts_do_not_change_with_trailing_newlines(text: str, extra: int) -> None:
    padded = text + "\n" * extra
    assert count_section_markers(padded) == count_section_markers(text)
    assert count_wall_markers(padded) == count_wall_markers(text)
    assert meets_body_floor(padded) == meets_body_floor(text)
    assert declared_role_line(padded) == declared_role_line(text)


@given(text=st.text(alphabet=[*"abcXYZ 19", *ALL_SPECIALS], max_size=160))
def test_quality_never_raises(text: str) -> None:
    assert isinstance(count_section_markers(text), int)
    assert isinstance(count_wall_markers(text), int)
    assert isinstance(meets_body_floor(text), bool)
    assert declared_role_line(text) is None or isinstance(declared_role_line(text), str)


# --- strip_header (lanes/jobapps.strip_header) ---

_RULE = "=" * 80
_MARKER = f"{_RULE}\nJOB DESCRIPTION\n{_RULE}"
_BODY = "We are hiring a backend engineer.\nRequirements: 2+ years of Python.\n"


def test_strip_header_returns_the_body_after_the_separator() -> None:
    assert strip_header(f"Company: Acme\n{_MARKER}\n\n{_BODY}") == _BODY
    assert strip_header(f"Company: Acme\n{_MARKER}") == ""
    assert strip_header(f"Company: Acme\n{_BODY}") is None
    assert strip_header("") is None
    assert strip_header(f"{_MARKER}\n\n{_MARKER}\n\n{_BODY}") == f"{_MARKER}\n\n{_BODY}"


_STRIP_TOKENS = ["abc", "\n", _MARKER, f"{_RULE}\n", "JOB DESCRIPTION", *ALL_SPECIALS]
_strip_texts = st.builds(
    "".join, st.lists(st.sampled_from(_STRIP_TOKENS), min_size=1, max_size=8)
)


@given(text=_strip_texts)
@example(text=f"hdr\n{_MARKER}\n\nbody")
def test_strip_header_is_none_or_a_suffix_and_never_raises(text: str) -> None:
    result = strip_header(text)
    assert result is None or text.endswith(result)
    if _MARKER in text:
        assert result is not None
        assert len(result) < len(text)


# --- detection spans (eligibility/detect.py) ---
#
# "\n" is excluded from the whitespace separators: _SENTENCE_SPLIT cuts there
# by design, so a bar split by a newline is two units, not one.

_WHITESPACE_SEPS = [" ", "\u2028", "\u2029", "\x85", "\xa0", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


@given(sep=st.sampled_from(_WHITESPACE_SEPS), gap=st.integers(min_value=0, max_value=4))
@example(sep="\u2028", gap=1)
@example(sep="\x85", gap=0)
def test_detect_spans_slice_the_body(sep: str, gap: int) -> None:
    words = ["5", "years", "of", "experience", "required."]
    gaps = [sep if i == gap else " " for i in range(4)]
    body = words[0] + gaps[0] + words[1] + gaps[1] + words[2] + gaps[2] + words[3] + gaps[3] + words[4]
    found = detect(body, CATALOG, enabled_families=ALL_FAMILIES)
    assert [d.pattern.id for d in found] == ["total_years_minimum"]
    for detection in found:
        start, end = detection.span
        assert 0 <= start < end <= len(body)
        assert " ".join(body[start:end].split()) == "5 years of experience"


@pytest.mark.parametrize("ch", ALL_SPECIALS, ids=[repr(c) for c in ALL_SPECIALS])
def test_detect_finds_a_bar_after_any_special(ch: str) -> None:
    body = f"Team notes.{ch}5 years of experience required."
    found = detect(body, CATALOG, enabled_families=ALL_FAMILIES)
    assert [d.pattern.id for d in found] == ["total_years_minimum"]
    for detection in found:
        start, end = detection.span
        assert body[start:end] == "5 years of experience"


_BARS = ["5 years of experience", "Must be a US citizen", "Bachelor's degree required"]


@given(
    bars=st.lists(st.sampled_from(_BARS), min_size=1, max_size=3, unique=True),
    noise=st.lists(st.sampled_from(["Team notes.", " ", *ALL_SPECIALS]), min_size=4, max_size=4),
)
def test_every_detected_span_lies_on_a_stated_bar(bars: list[str], noise: list[str]) -> None:
    body = noise[0]
    for bar, after in zip(bars, noise[1:], strict=False):
        body += f"{bar}.\n{after}"
    found = detect(body, CATALOG, enabled_families=ALL_FAMILIES)
    assert found
    for detection in found:
        start, end = detection.span
        assert start < end
        assert any(body[start:end] in bar for bar in bars)


def test_qualifications_span_is_the_lines_under_the_header() -> None:
    body = "Qualifications:\n- 5 years of experience.\n- Python.\nBenefits:\n- Lunch."
    assert qualifications_span(body) == ["- 5 years of experience.", "- Python."]
    assert qualifications_span("No header here.\nJust prose.") == []
