"""Payload fuzzing for the four single-request providers, from their captured boards."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from boardwatch.core.models import BoardSnapshot, RawPosting
from boardwatch.providers.ashby import AshbyProvider
from boardwatch.providers.greenhouse import GreenhouseProvider
from boardwatch.providers.lever import LeverProvider
from boardwatch.providers.workable import WorkableProvider

URL = "https://example.test/board"

# The fields each provider keys and titles a row by, per its module header:
# Workable identity is `shortcode`, never `id`; Lever's title is `text`.
ID_KEY = {"ashby": "id", "greenhouse": "id", "lever": "id", "workable": "shortcode"}
TITLE_KEY = {"ashby": "title", "greenhouse": "title", "lever": "text", "workable": "title"}
BODY_KEY = {
    "ashby": "descriptionHtml",
    "greenhouse": "content",
    "lever": "descriptionPlain",
    "workable": "description",
}
PROVIDERS: dict[str, Any] = {
    "ashby": AshbyProvider(),
    "greenhouse": GreenhouseProvider(),
    "lever": LeverProvider(),
    "workable": WorkableProvider(),
}
# Ids/titles read off the captured boards by hand, in payload order.
EXPECTED_IDS: dict[str, list[str]] = {
    "ashby": [
        "ashby-0001", "ashby-0002", "ashby-0003", "ashby-0004",
        "ashby-0005", "ashby-0006", "ashby-0007",
    ],
    "greenhouse": ["6000001", "6000002", "6000003", "6000004", "6000005"],
    "lever": [
        "a1000000-0000-4000-8000-000000000001",
        "a1000000-0000-4000-8000-000000000002",
        "a1000000-0000-4000-8000-000000000003",
        "a1000000-0000-4000-8000-000000000004",
        "a1000000-0000-4000-8000-000000000005",
        "a1000000-0000-4000-8000-000000000006",
    ],
    "workable": ["AAAA111111", "BBBB222222", "CCCC333333", "DDDD444444", "EEEE555555"],
}
EXPECTED_TITLES: dict[str, list[str]] = {
    "ashby": [
        "Senior Software Engineer", "Staff Product Manager", "Engineering Manager",
        "Product Designer", "Data Scientist", "Account Executive",
        "Software Engineer, Platform",
    ],
    "greenhouse": [
        "Senior Software Engineer, Platform", "Android Engineer", "Product Designer",
        "Staff Data Scientist", "Engineering Manager, Payments",
    ],
    "lever": [
        "Senior Software Engineer, Platform", "Product Designer",
        "Staff Backend Engineer", "Account Executive, Mid-Market",
        "Data Scientist", "Engineering Manager",
    ],
    "workable": [
        "Senior Backend Engineer", "Product Designer",
        "Sales Development Representative", "Marketing Intern", "Support Specialist",
    ],
}
# What ashby's compensation contract (module header) gives each captured row:
# (salary_min, salary_max, salary_currency, salary_period), by hand.
ASHBY_SALARIES: list[tuple[float | None, float | None, str | None, str | None]] = [
    (180000.0, 220000.0, "USD", "year"),
    (200000.0, None, "USD", "year"),
    (None, None, None, None),
    (None, None, None, None),
    (None, None, None, None),
    (12000.0, 15000.0, "USD", "month"),
    (180000.0, 220000.0, "USD", "year"),
]


def _load(name: str) -> Any:
    return json.loads((Path(__file__).parents[1] / "fixtures" / name / "normal.json").read_bytes())


def _rows(payload: Any) -> list[Any]:
    return payload if isinstance(payload, list) else payload["jobs"]


def _encode(payload: Any) -> bytes:
    return json.dumps(payload).encode()


def _parse(name: str, payload: Any) -> BoardSnapshot:
    return PROVIDERS[name].parse_payload(_encode(payload), url=URL)


def _parse_bytes(name: str, content: bytes) -> BoardSnapshot:
    return PROVIDERS[name].parse_payload(content, url=URL)


def _without_raw(posting: RawPosting) -> dict[str, Any]:
    data = posting.model_dump()
    data.pop("raw_json")
    return data


def _check_posting(name: str, posting: RawPosting) -> None:
    assert posting.provider_posting_id
    assert posting.title
    for stamp in (posting.posted_at, posting.updated_at):
        assert stamp is None or stamp.tzinfo is None
    if name == "ashby":
        # Written iff exactly one salary range in one currency with a recognized
        # interval; a one-sided range maps the present side; otherwise all NULL.
        if posting.salary_currency is None:
            assert posting.salary_min is None
            assert posting.salary_max is None
            assert posting.salary_period is None
        else:
            assert posting.salary_period in {"year", "month", "week", "day", "hour"}
            assert posting.salary_min is not None or posting.salary_max is not None
    else:
        # The other three never write salary scalars (headers: D25 / D19).
        assert posting.salary_min is None
        assert posting.salary_max is None
        assert posting.salary_currency is None
        assert posting.salary_period is None


def _status_for(name: str, payload: Any) -> BoardSnapshot:
    snap = _parse(name, payload)
    rows = _rows(payload)
    assert snap.status == "complete"
    assert snap.error is None
    assert [p.provider_posting_id for p in snap.postings] == [
        str(row[ID_KEY[name]]) for row in rows
    ]
    assert [p.title for p in snap.postings] == EXPECTED_TITLES[name]
    assert snap.board_enumerated == len(EXPECTED_IDS[name])
    for posting in snap.postings:
        _check_posting(name, posting)
    return snap


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_captured_board_parses_exactly(name: str) -> None:
    snap = _status_for(name, _load(name))
    assert [p.provider_posting_id for p in snap.postings] == EXPECTED_IDS[name]
    if name == "ashby":
        assert [
            (p.salary_min, p.salary_max, p.salary_currency, p.salary_period)
            for p in snap.postings
        ] == ASHBY_SALARIES
    if name == "greenhouse":
        assert snap.board_reported_total == 5


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_empty_board_is_complete_and_empty(name: str) -> None:
    payload: Any = [] if name == "lever" else {"jobs": []}
    if name == "greenhouse":
        payload["meta"] = {"total": 0}
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert snap.postings == []
    assert snap.error is None
    assert snap.board_enumerated == 0
    if name == "greenhouse":
        assert snap.board_reported_total == 0


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize(
    "content",
    [
        b"",
        b" ",
        b"<html>nope</html>",
        b"{",
        b'{"jobs": [',
        b"\x00\x01\x02",
        b"\xff\xfe{}",
        b"null",
        b"42",
        b"true",
        b'"a string"',
        b"{}",
    ],
)
def test_bad_body_is_failed_with_error_and_no_postings(name: str, content: bytes) -> None:
    snap = _parse_bytes(name, content)
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error


@pytest.mark.parametrize("name", ["ashby", "greenhouse", "workable"])
@pytest.mark.parametrize("value", [None, 42, "x", True, {"a": 1}])
def test_jobs_not_a_list_is_failed(name: str, value: Any) -> None:
    payload = _load(name)
    payload["jobs"] = value
    snap = _parse(name, payload)
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("shape", ["null", "number", "string", "bool", "object"])
def test_wrong_top_level_shape_is_failed(name: str, shape: str) -> None:
    payload: Any = {
        "null": None,
        "number": 42,
        "string": "hello",
        "bool": True,
        "object": {"nope": 1},
    }[shape]
    snap = _parse(name, payload)
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_truncated_body_is_failed(name: str) -> None:
    content = (Path(__file__).parents[1] / "fixtures" / name / "normal.json").read_bytes()
    snap = _parse_bytes(name, content[:200])
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("key", ["id-or-shortcode", "title"])
def test_deleting_required_key_from_one_row_is_partial(name: str, key: str) -> None:
    payload = _load(name)
    field = ID_KEY[name] if key == "id-or-shortcode" else TITLE_KEY[name]
    del _rows(payload)[1][field]
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "partial"
    assert len(snap.postings) == total - 1
    assert snap.error is not None
    assert snap.error.startswith(f"1 of {total} ")
    assert [p.provider_posting_id for p in snap.postings] == [
        pid for i, pid in enumerate(EXPECTED_IDS[name]) if i != 1
    ]


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("bad", [None, 42, "hello", [1, 2], True])
def test_non_object_row_is_partial(name: str, bad: Any) -> None:
    payload = _load(name)
    _rows(payload)[1] = bad
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "partial"
    assert len(snap.postings) == total - 1
    assert snap.error is not None
    assert snap.error.startswith(f"1 of {total} ")
    assert [p.provider_posting_id for p in snap.postings] == [
        pid for i, pid in enumerate(EXPECTED_IDS[name]) if i != 1
    ]


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_every_row_bad_is_failed_with_true_count(name: str) -> None:
    payload = _load(name)
    for row in _rows(payload):
        del row[TITLE_KEY[name]]
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error == f"all {total} {'postings' if name == 'lever' else 'jobs'} failed to parse"


def test_workable_all_failed_board_still_enumerates() -> None:
    snap = _parse("workable", {"jobs": [{"shortcode": "AAA"}]})
    assert snap.status == "failed"
    assert snap.board_enumerated == 1


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("count", [2, 4])
def test_error_states_true_failure_count(name: str, count: int) -> None:
    payload = _load(name)
    rows = _rows(payload)
    for index in range(count):
        del rows[index][TITLE_KEY[name]]
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "partial"
    assert len(snap.postings) == total - count
    assert snap.error is not None
    # The count is stated up front; only the first three details are joined.
    assert snap.error.startswith(f"{count} of {total} ")


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("index", [0, 2, 4])
def test_broken_row_leaves_every_other_posting_untouched(name: str, index: int) -> None:
    base = _parse(name, _load(name))
    payload = _load(name)
    del _rows(payload)[index][TITLE_KEY[name]]
    snap = _parse(name, payload)
    assert snap.status == "partial"
    expected = [p for i, p in enumerate(base.postings) if i != index]
    assert snap.postings == expected


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_unknown_row_key_changes_nothing_but_raw_json(name: str) -> None:
    base = _parse(name, _load(name))
    payload = _load(name)
    _rows(payload)[1]["zzz_unknown"] = {"nested": [1, 2, 3]}
    snap = _parse(name, payload)
    assert snap.status == base.status
    assert snap.board_enumerated == base.board_enumerated
    assert [_without_raw(p) for p in snap.postings] == [_without_raw(p) for p in base.postings]
    assert snap.postings[1].raw_json["zzz_unknown"] == {"nested": [1, 2, 3]}


@pytest.mark.parametrize("name", ["ashby", "greenhouse", "workable"])
def test_unknown_top_level_key_changes_nothing(name: str) -> None:
    base = _parse(name, _load(name))
    payload = _load(name)
    payload["zzz_top"] = "hello"
    snap = _parse(name, payload)
    assert snap.status == base.status
    assert snap.postings == base.postings
    assert snap.board_enumerated == base.board_enumerated
    assert snap.board_reported_total == base.board_reported_total


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_row_order_is_kept_when_reversed(name: str) -> None:
    payload = _load(name)
    _rows(payload).reverse()
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert [p.provider_posting_id for p in snap.postings] == list(reversed(EXPECTED_IDS[name]))
    assert [p.title for p in snap.postings] == list(reversed(EXPECTED_TITLES[name]))


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_duplicate_row_counts_once_in_enumerated(name: str) -> None:
    payload = _load(name)
    rows = _rows(payload)
    rows.append(copy.deepcopy(rows[0]))
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "complete"
    assert len(snap.postings) == total + 1
    assert snap.board_enumerated == total
    assert [p.provider_posting_id for p in snap.postings] == EXPECTED_IDS[name] + [
        EXPECTED_IDS[name][0]
    ]


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_dropped_row_is_absent(name: str) -> None:
    payload = _load(name)
    del _rows(payload)[2]
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert [p.provider_posting_id for p in snap.postings] == [
        pid for i, pid in enumerate(EXPECTED_IDS[name]) if i != 2
    ]
    assert snap.board_enumerated == len(EXPECTED_IDS[name]) - 1


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize(
    "title",
    ["", "   ", " \u00a0 ", "\u2028", "\u2029", "\x85", "\r", "\x0b", "\x0c", "\t\n"],
)
def test_blank_title_row_fails(name: str, title: str) -> None:
    payload = _load(name)
    _rows(payload)[0][TITLE_KEY[name]] = title
    snap = _parse(name, payload)
    total = len(EXPECTED_IDS[name])
    assert snap.status == "partial"
    assert len(snap.postings) == total - 1
    assert snap.error is not None
    assert snap.error.startswith(f"1 of {total} ")
    assert EXPECTED_IDS[name][0] not in {p.provider_posting_id for p in snap.postings}


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize(
    "title",
    ["\u200b", "\ufeff", "e\u0301", "\U0001f600", "\x00", "Engineer \u2028 X"],
)
def test_unusual_but_real_title_parses(name: str, title: str) -> None:
    payload = _load(name)
    _rows(payload)[0][TITLE_KEY[name]] = title
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert snap.postings[0].title == title.strip()
    assert snap.postings[0].title


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("no_id", ["", "  ", None])
def test_a_row_with_no_usable_id_is_not_a_posting(name: str, no_id: str | None) -> None:
    payload = _load(name)
    _rows(payload)[0][ID_KEY[name]] = no_id
    snap = _parse(name, payload)
    assert [p.provider_posting_id for p in snap.postings] == EXPECTED_IDS[name][1:]
    assert snap.status == "partial"
    assert snap.board_enumerated == len(EXPECTED_IDS[name]) - 1


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_json_nested_past_the_parser_is_a_failed_board(name: str) -> None:
    # `json.loads` raises RecursionError, not ValueError, past a depth that varies by version.
    deep = b"[" * 1_000_000
    with pytest.raises(RecursionError):
        json.loads(deep)
    snap = PROVIDERS[name].parse_payload(deep, url="https://example.test/board")
    assert snap.status == "failed"
    assert snap.postings == []


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("new_id", [0, 42, 1.5, 10**40])
def test_numeric_id_is_stringified(name: str, new_id: int | float) -> None:
    payload = _load(name)
    _rows(payload)[0][ID_KEY[name]] = new_id
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert snap.postings[0].provider_posting_id == str(new_id)
    assert snap.board_enumerated == len(EXPECTED_IDS[name])


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_ids_colliding_after_stringification_count_once(name: str) -> None:
    payload = _load(name)
    rows = _rows(payload)
    rows[0][ID_KEY[name]] = 1
    rows[1][ID_KEY[name]] = "1"
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert [p.provider_posting_id for p in snap.postings[:2]] == ["1", "1"]
    assert snap.board_enumerated == len(EXPECTED_IDS[name]) - 1


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_board_enumerated_matches_count_listed_ids(name: str) -> None:
    # The census counts distinct str(id) over rows whose id is not None, before
    # any row fails to parse: id-less and null-id rows do not count.
    payload = _load(name)
    rows = _rows(payload)
    del rows[1][ID_KEY[name]]
    rows[2][ID_KEY[name]] = None
    rows[3][TITLE_KEY[name]] = ""
    snap = _parse(name, payload)
    assert snap.board_enumerated == len(EXPECTED_IDS[name]) - 2


@pytest.mark.parametrize("name", ["ashby", "greenhouse", "workable"])
def test_missing_jobs_key_is_failed(name: str) -> None:
    payload = _load(name)
    del payload["jobs"]
    snap = _parse(name, payload)
    assert snap.status == "failed"
    assert snap.postings == []
    assert snap.error


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_minimal_row_parses(name: str) -> None:
    row = {ID_KEY[name]: "x1", TITLE_KEY[name]: "Engineer X"}
    payload: Any = [row] if name == "lever" else {"jobs": [row]}
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert len(snap.postings) == 1
    posting = snap.postings[0]
    assert posting.provider_posting_id == "x1"
    assert posting.title == "Engineer X"
    assert posting.body_text == ""
    assert posting.locations == []
    assert posting.posted_at is None
    assert posting.updated_at is None
    assert snap.board_enumerated == 1


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize(
    "value",
    [None, "", 0, 42, 1.5, True, [1, 2], {"a": 1}, 10**30],
)
def test_body_field_of_any_type_does_not_raise(name: str, value: Any) -> None:
    payload = _load(name)
    _rows(payload)[0][BODY_KEY[name]] = value
    snap = _parse(name, payload)
    # A lever plain-text body must be text; falsy values are dropped by its join.
    if name == "lever" and value and not isinstance(value, str):
        assert snap.status == "partial"
        assert len(snap.postings) == 5
    else:
        assert snap.status == "complete"
        assert len(snap.postings) == len(EXPECTED_IDS[name])
        for posting in snap.postings:
            _check_posting(name, posting)


@pytest.mark.parametrize("name", list(PROVIDERS))
def test_unicode_torture_body_does_not_raise(name: str) -> None:
    payload = _load(name)
    text = "hi\x00there\u2028\u2029\x85\u00a0\u200b\ufeff e\u0301 \U0001f600 \r\x0b\x0c"
    _rows(payload)[0][BODY_KEY[name]] = text if name == "lever" else f"<p>{text}</p>"
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert "hi" in snap.postings[0].body_text
    assert "\U0001f600" in snap.postings[0].body_text


def _ashby_comp(**overrides: Any) -> dict[str, Any]:
    component: dict[str, Any] = {
        "compensationType": "Salary",
        "interval": "1 YEAR",
        "currencyCode": "USD",
        "minValue": 180000,
        "maxValue": 220000,
    }
    component.update(overrides)
    return {"compensationTiers": [{"components": [component]}]}


@pytest.mark.parametrize(
    ("comp", "expected"),
    [
        (_ashby_comp(), (180000.0, 220000.0, "USD", "year")),
        (_ashby_comp(minValue=None), (None, 220000.0, "USD", "year")),
        (_ashby_comp(maxValue=None), (180000.0, None, "USD", "year")),
        (_ashby_comp(minValue=None, maxValue=None), (None, None, None, None)),
        (_ashby_comp(interval="1 QUARTER"), (None, None, None, None)),
        (_ashby_comp(currencyCode=""), (None, None, None, None)),
        (_ashby_comp(compensationType="Equity"), (None, None, None, None)),
        (None, (None, None, None, None)),
        (42, (None, None, None, None)),
        ({"compensationTiers": []}, (None, None, None, None)),
        ({"compensationTiers": [{"components": []}]}, (None, None, None, None)),
        (
            {"compensationTiers": [{"components": [{"compensationType": "Salary"}]}]},
            (None, None, None, None),
        ),
    ],
)
def test_ashby_compensation_contract(comp: Any, expected: tuple[Any, ...]) -> None:
    payload = _load("ashby")
    _rows(payload)[0]["compensation"] = comp
    snap = _parse("ashby", payload)
    assert snap.status == "complete"
    posting = snap.postings[0]
    assert (
        posting.salary_min, posting.salary_max, posting.salary_currency, posting.salary_period
    ) == expected
    assert posting.raw_json["compensation"] == comp


@pytest.mark.parametrize(
    "comp",
    [
        _ashby_comp(minValue="not-a-number"),
        _ashby_comp(minValue=[1]),
        _ashby_comp(maxValue={"a": 1}),
        _ashby_comp(minValue=10**400),
        {"compensationTiers": 42},
        {"compensationTiers": [{"components": 42}]},
    ],
)
def test_ashby_unreadable_compensation_drops_only_that_row(comp: Any) -> None:
    payload = _load("ashby")
    _rows(payload)[0]["compensation"] = comp
    snap = _parse("ashby", payload)
    assert snap.status == "partial"
    assert len(snap.postings) == 6
    assert snap.error is not None
    assert snap.error.startswith("1 of 7 ")


@pytest.mark.parametrize(
    ("value", "expected_posted"),
    [
        ("2026-01-15T09:00:00.000+00:00", "2026-01-15 09:00:00"),
        ("2026-01-01T12:00:00", "2026-01-01 12:00:00"),
        ("2026-01-01T12:00:00+05:00", "2026-01-01 07:00:00"),
        ("not-a-date", None),
        (123, None),
        (None, None),
        ("", None),
    ],
)
def test_ashby_published_at(value: Any, expected_posted: str | None) -> None:
    payload = _load("ashby")
    _rows(payload)[0]["publishedAt"] = value
    snap = _parse("ashby", payload)
    assert snap.status == "complete"
    posted = snap.postings[0].posted_at
    assert (str(posted) if posted is not None else None) == expected_posted


@pytest.mark.parametrize(
    ("value", "expected_posted"),
    [
        ("2026-01-21T19:08:45-05:00", "2026-01-22 00:08:45"),
        ("2026-01-01T00:00:00Z", "2026-01-01 00:00:00"),
        ("2026-01-01", "2026-01-01 00:00:00"),
        ("junk", None),
        (123, None),
    ],
)
def test_greenhouse_first_published(value: Any, expected_posted: str | None) -> None:
    payload = _load("greenhouse")
    _rows(payload)[0]["first_published"] = value
    snap = _parse("greenhouse", payload)
    assert snap.status == "complete"
    posted = snap.postings[0].posted_at
    assert (str(posted) if posted is not None else None) == expected_posted


def test_greenhouse_falls_back_to_created_at() -> None:
    payload = _load("greenhouse")
    rows = _rows(payload)
    rows[0]["first_published"] = "junk"
    rows[0]["created_at"] = "2026-02-02T03:04:05Z"
    snap = _parse("greenhouse", payload)
    assert snap.status == "complete"
    assert str(snap.postings[0].posted_at) == "2026-02-02 03:04:05"


@pytest.mark.parametrize(
    ("meta", "expected_total"),
    [
        ({"total": 97}, 97),
        ({"total": 5.7}, 5),
        ({"total": -3}, 0),
        ({"total": 0}, 0),
        ({"total": None}, None),
        ({"total": "5"}, None),
        ({"total": True}, None),
        (None, None),
        ("not-a-dict", None),
    ],
)
def test_greenhouse_meta_total(meta: Any, expected_total: int | None) -> None:
    payload = _load("greenhouse")
    payload["meta"] = meta
    snap = _parse("greenhouse", payload)
    assert snap.status == "complete"
    assert snap.board_reported_total == expected_total
    assert snap.board_enumerated == 5


def test_greenhouse_absent_meta_total_is_none() -> None:
    payload = _load("greenhouse")
    del payload["meta"]
    snap = _parse("greenhouse", payload)
    assert snap.status == "complete"
    assert snap.board_reported_total is None


@pytest.mark.parametrize("token", [b"NaN", b"Infinity", b"-Infinity"])
def test_greenhouse_non_finite_meta_total_is_none(token: bytes) -> None:
    content = (
        b'{"meta": {"total": ' + token + b'}, "jobs": [{"id": 1, "title": "A"}]}'
    )
    snap = _parse_bytes("greenhouse", content)
    assert snap.status == "complete"
    assert len(snap.postings) == 1
    assert snap.board_reported_total is None


@pytest.mark.parametrize(
    ("value", "expected_posted"),
    [
        (1768467600000, "2026-01-15 09:00:00"),
        (0, "1970-01-01 00:00:00"),
        ("1768467600000", None),
        (None, None),
    ],
)
def test_lever_created_at_is_epoch_milliseconds(
    value: Any, expected_posted: str | None
) -> None:
    payload = _load("lever")
    _rows(payload)[0]["createdAt"] = value
    snap = _parse("lever", payload)
    assert snap.status == "complete"
    posted = snap.postings[0].posted_at
    assert (str(posted) if posted is not None else None) == expected_posted


@pytest.mark.parametrize("value", [10**20, float("inf")])
def test_lever_out_of_range_created_at_drops_only_that_row(value: Any) -> None:
    payload = _load("lever")
    _rows(payload)[0]["createdAt"] = value
    snap = _parse("lever", payload)
    assert snap.status == "partial"
    assert len(snap.postings) == 5
    assert snap.error is not None
    assert snap.error.startswith("1 of 6 ")


@pytest.mark.parametrize("token", [b"NaN", b"Infinity", b"1e999"])
def test_lever_non_finite_created_at_drops_only_that_row(token: bytes) -> None:
    content = (Path(__file__).parents[1] / "fixtures" / "lever" / "normal.json").read_bytes()
    content = content.replace(b"1768467600000", token, 1)
    snap = _parse_bytes("lever", content)
    assert snap.status == "partial"
    assert len(snap.postings) == 5
    assert snap.error is not None
    assert snap.error.startswith("1 of 6 ")


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ("categories-str", "categories must be an object"),
        ("description-int", "descriptionPlain must be text"),
        ("lists-str", "lists entries must be objects"),
    ],
)
def test_lever_malformed_sections_drop_only_that_row(bad: str, why: str) -> None:
    payload = _load("lever")
    row = _rows(payload)[0]
    if bad == "categories-str":
        row["categories"] = "x"
    elif bad == "description-int":
        row["descriptionPlain"] = 42
    else:
        row["lists"] = "x"
    snap = _parse("lever", payload)
    assert snap.status == "partial", why
    assert len(snap.postings) == 5, why
    assert snap.error is not None and snap.error.startswith("1 of 6 "), why


@pytest.mark.parametrize(
    ("value", "expected_posted"),
    [
        ("2026-03-30", "2026-03-30 00:00:00"),
        (" 2026-03-30 ", "2026-03-30 00:00:00"),
        ("2026/03/30", None),
        ("2026-03-30T10:00:00Z", None),
        ("2026-13-01", None),
        (20260330, None),
        (None, None),
        ("", None),
    ],
)
def test_workable_published_on_is_date_only(value: Any, expected_posted: str | None) -> None:
    payload = _load("workable")
    _rows(payload)[0]["published_on"] = value
    snap = _parse("workable", payload)
    assert snap.status == "complete"
    posted = snap.postings[0].posted_at
    assert (str(posted) if posted is not None else None) == expected_posted
    assert snap.postings[0].updated_at is None


@pytest.mark.parametrize("value", ["Remote - US", 42, None, True])
def test_workable_telecommuting(value: Any) -> None:
    payload = _load("workable")
    _rows(payload)[0]["telecommuting"] = value
    snap = _parse("workable", payload)
    assert snap.status == "complete"
    assert snap.postings[0].remote_policy == ("remote" if value else "unknown")


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize(
    "extra",
    [
        {"location": "Remote - US"},
        {"location": 42},
        {"location": {"name": "Remote"}},
        {"department": 42},
        {"url": 42},
    ],
)
def test_extra_field_noise_does_not_raise_or_break_row(name: str, extra: dict[str, Any]) -> None:
    # Noise on a field each provider reads loosely: the row must survive with
    # its id and title intact. A non-iterable `offices` is covered separately.
    payload = _load(name)
    row = _rows(payload)[0]
    for key, value in extra.items():
        row[key] = value
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert [p.provider_posting_id for p in snap.postings] == EXPECTED_IDS[name]
    assert snap.postings[0].title == EXPECTED_TITLES[name][0]
    for posting in snap.postings:
        _check_posting(name, posting)


def test_greenhouse_non_iterable_offices_drops_only_that_row() -> None:
    payload = _load("greenhouse")
    _rows(payload)[0]["offices"] = 42
    snap = _parse("greenhouse", payload)
    assert snap.status == "partial"
    assert len(snap.postings) == 4
    assert snap.error is not None
    assert snap.error.startswith("1 of 5 ")


@pytest.mark.parametrize("name", list(PROVIDERS))
@pytest.mark.parametrize("depth", [10, 100])
def test_moderately_nested_body_is_failed_not_raised(name: str, depth: int) -> None:
    content = ("[" * depth + "]" * depth).encode()
    snap = _parse_bytes(name, content)
    assert snap.status == "failed"
    assert snap.postings == []


# --- Hypothesis: real payload shapes with noise, so the code is actually reached.

_NOISE_TEXT = st.text(
    alphabet=st.characters(
        exclude_categories=("Cc", "Cs"),
        include_characters=(
            "\u2028\u2029\x85\u00a0\u200b\ufeff\u0301\r\x0b\x0c\x00\U0001f600"
        ),
    ),
    max_size=24,
)

def _check_only_row_zero_moved(name: str, snap: BoardSnapshot) -> None:
    """Row 0 parsed or it did not, and the status says which; no other row noticed."""
    total = len(EXPECTED_IDS[name])
    lost = total - len(snap.postings)
    assert (lost, snap.status) in {(0, "complete"), (1, "partial")}
    assert snap.postings[1 - lost :] == _parse(name, _load(name)).postings[1:]
    for posting in snap.postings:
        _check_posting(name, posting)


_SCALARS: Any = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(max_value=10**30),
    st.floats(allow_infinity=False, allow_nan=False),
    st.text(max_size=20),
    st.lists(st.integers(max_value=100), max_size=3),
    st.dictionaries(st.text(max_size=8), st.integers(max_value=100), max_size=2),
)


@given(name=st.sampled_from(list(PROVIDERS)), raw=st.binary(max_size=512))
@example(name="ashby", raw=b"")
@example(name="lever", raw=b"\x00\xff{")
def test_fuzz_any_bytes_never_raises(name: str, raw: bytes) -> None:
    snap = _parse_bytes(name, raw)
    assert snap.status in {"complete", "partial", "failed"}
    for posting in snap.postings:
        _check_posting(name, posting)


@given(name=st.sampled_from(list(PROVIDERS)), value=_SCALARS)
@example(name="lever", value=42)
@example(name="ashby", value=None)
@example(name="workable", value="")
def test_fuzz_id_value_never_raises(name: str, value: Any) -> None:
    payload = _load(name)
    _rows(payload)[0][ID_KEY[name]] = value
    snap = _parse(name, payload)
    _check_only_row_zero_moved(name, snap)


@given(name=st.sampled_from(list(PROVIDERS)), value=_SCALARS)
@example(name="lever", value=42)
@example(name="workable", value="")
def test_fuzz_title_value_never_raises(name: str, value: Any) -> None:
    payload = _load(name)
    _rows(payload)[0][TITLE_KEY[name]] = value
    snap = _parse(name, payload)
    _check_only_row_zero_moved(name, snap)


@given(name=st.sampled_from(list(PROVIDERS)), text=_NOISE_TEXT)
@example(name="ashby", text="\u2028")
@example(name="lever", text="\u200b")
def test_fuzz_title_text_keeps_other_rows(name: str, text: str) -> None:
    payload = _load(name)
    _rows(payload)[0][TITLE_KEY[name]] = text
    snap = _parse(name, payload)
    _check_only_row_zero_moved(name, snap)
    if text.strip():
        assert snap.status == "complete"
        assert snap.postings[0].title == text.strip()
    else:
        assert snap.status == "partial"
        assert len(snap.postings) == len(EXPECTED_IDS[name]) - 1


@given(
    name=st.sampled_from(list(PROVIDERS)),
    row=st.one_of(
        st.none(), st.integers(), st.text(max_size=12),
        st.lists(st.integers(), max_size=3),
    ),
)
@example(name="workable", row=None)
@example(name="ashby", row=42)
def test_fuzz_non_object_row_isolates(name: str, row: Any) -> None:
    base = _parse(name, _load(name))
    payload = _load(name)
    _rows(payload)[1] = row
    snap = _parse(name, payload)
    assert snap.status == "partial"
    assert len(snap.postings) == len(EXPECTED_IDS[name]) - 1
    assert snap.postings == [p for i, p in enumerate(base.postings) if i != 1]


@given(name=st.sampled_from(list(PROVIDERS)), value=_NOISE_TEXT)
@example(name="greenhouse", value="Remote")
def test_fuzz_unknown_key_value_never_raises(name: str, value: str) -> None:
    payload = _load(name)
    _rows(payload)[0]["zzz_fuzz"] = value
    snap = _parse(name, payload)
    assert snap.status == "complete"
    assert snap.postings[0].raw_json["zzz_fuzz"] == value
