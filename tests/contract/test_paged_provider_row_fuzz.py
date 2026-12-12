"""Row, total and date fuzzing for the paged and detail providers.

Captured rows are mutated field by field; served boards keep every good row
when one is broken, and a page that cannot be read is never `complete`.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from hypothesis import assume, example, given
from hypothesis import strategies as st

from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers.amazon import AmazonProvider
from boardwatch.providers.amazon import _parse_posted as amazon_posted
from boardwatch.providers.amazon import _stated_total as amazon_total
from boardwatch.providers.amazon import parse_job as amazon_parse
from boardwatch.providers.apple import AppleProvider
from boardwatch.providers.apple import _posted_at as apple_posted
from boardwatch.providers.apple import parse_posting as apple_parse
from boardwatch.providers.eightfold import EightfoldProvider
from boardwatch.providers.eightfold import _epoch_to_naive_utc as eightfold_posted
from boardwatch.providers.eightfold import parse_posting as eightfold_parse
from boardwatch.providers.jibe import JibeProvider
from boardwatch.providers.jibe import _parse_dt as jibe_posted
from boardwatch.providers.jibe import _reported_total as jibe_total
from boardwatch.providers.jibe import parse_job as jibe_parse
from boardwatch.providers.oraclehcm import OracleHCMProvider
from boardwatch.providers.oraclehcm import _iso_to_naive_utc as oracle_posted
from boardwatch.providers.oraclehcm import _total as oracle_total
from boardwatch.providers.oraclehcm import parse_posting as oracle_parse
from boardwatch.providers.phenom import PhenomProvider
from boardwatch.providers.phenom import _iso_to_naive_utc as phenom_posted
from boardwatch.providers.phenom import parse_posting as phenom_parse
from boardwatch.providers.smartrecruiters import SmartRecruitersProvider
from boardwatch.providers.smartrecruiters import _iso_to_naive_utc as smart_posted
from boardwatch.providers.smartrecruiters import parse_posting as smart_parse
from boardwatch.providers.tiktok import TikTokProvider
from boardwatch.providers.tiktok import _stated_total as tiktok_total
from boardwatch.providers.tiktok import parse_job as tiktok_parse
from boardwatch.providers.workday import WorkdayProvider
from boardwatch.providers.workday import _iso_to_naive_utc as workday_posted
from boardwatch.providers.workday import _posting_count as workday_count
from boardwatch.providers.workday import _stated_total as workday_stated
from boardwatch.providers.workday import _uncapped_total as workday_uncapped
from boardwatch.providers.workday import parse_posting as workday_parse

pytestmark = pytest.mark.usefixtures("no_real_sleep")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

SPECIALS = [
    "\u2028", "\u2029", "\u0085", "\u00a0", "\u200b", "\ufeff",
    "e\u0301", "\r", "\x0b", "\x0c", "\U0001f600", "\x00",
]
REAL_TEXT = [
    "Senior Platform Engineer", "Staff Platform Engineer", "1001", "9000001",
    "/en/jobs/9000001/senior-platform-engineer", "2026-09-01T10:30:00+00:00",
    "September  4, 2026", "Remote", "Springfield, United States",
    "JR1000001", "100001BR", "sprocket-design-lead",
]
_MISSING: Any = object()


def _fx(provider: str, name: str) -> Any:
    return json.loads((FIXTURES / provider / name).read_bytes())


def _fetcher(tmp_path: Path) -> Fetcher:
    return Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1))


def _request(provider: str, slug: str, url: str, budget: int = 50) -> BoardRequest:
    return BoardRequest(
        provider=provider, slug=slug, url=url, detail_budget=budget,
    )


def _replacements() -> st.SearchStrategy[Any]:
    return st.one_of(
        st.just(_MISSING),
        st.none(),
        st.booleans(),
        st.integers(min_value=-10**6, max_value=10**6),
        st.floats(allow_nan=True, allow_infinity=True),
        st.one_of(
            st.text(max_size=24),
            st.sampled_from(SPECIALS),
            st.sampled_from(REAL_TEXT),
            st.text(alphabet="abcXYZ012 :/,+-TZ_", max_size=30),
        ),
        st.lists(st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8)), max_size=3),
        st.dictionaries(st.text(max_size=8), st.none(), max_size=2),
    )


def _json_values() -> st.SearchStrategy[Any]:
    return st.one_of(
        st.none(),
        st.booleans(),
        st.floats(allow_nan=True, allow_infinity=True),
        st.integers(min_value=-(10**18), max_value=10**18),
        st.one_of(
            st.text(max_size=24),
            st.sampled_from(SPECIALS),
            st.sampled_from(REAL_TEXT),
            st.text(alphabet="abc012 :/,+-TZ.", max_size=30),
        ),
        st.lists(st.one_of(st.none(), st.integers(), st.text(max_size=6)), max_size=3),
        st.dictionaries(st.text(max_size=6), st.integers(), max_size=2),
    )


def _mutated(base: dict[str, Any], field: str, replacement: Any) -> dict[str, Any]:
    row = copy.deepcopy(base)
    if replacement is _MISSING:
        row.pop(field, None)
    else:
        row[field] = copy.deepcopy(replacement)
    return row


def _ok(posting: RawPosting) -> None:
    assert posting.provider_posting_id != ""
    assert posting.title.strip() != ""


# ------------------------------------------------------------------ base rows

AMAZON_ROW: dict[str, Any] = _fx("amazon", "normal.json")["jobs"][0]
JIBE_ROW: dict[str, Any] = _fx("jibe", "normal.json")["jobs"][0]["data"]
TIKTOK_ROW: dict[str, Any] = _fx("tiktok", "normal.json")["data"]["job_post_list"][0]
APPLE_LISTED: dict[str, Any] = next(
    r for r in _fx("apple", "search_normal.json")["loaderData"]["search"]["searchResults"]
    if r["positionId"] == "900000002"
)
APPLE_DETAIL: dict[str, Any] = _fx("apple", "detail_normal.json")[
    "loaderData"]["jobDetails"]["jobsData"
]
EIGHTFOLD_LISTED: dict[str, Any] = _fx("eightfold", "search_normal.json")["data"]["positions"][0]
EIGHTFOLD_DETAIL: dict[str, Any] = _fx("eightfold", "detail_normal.json")["data"]
ORACLE_LISTED: dict[str, Any] = _fx("oraclehcm", "list_normal.json")["items"][0]["requisitionList"][0]
ORACLE_DETAIL: dict[str, Any] = _fx("oraclehcm", "detail_normal.json")["items"][0]
PHENOM_LISTED: dict[str, Any] = _fx("phenom", "list_normal.json")["refineSearch"]["data"]["jobs"][0]
PHENOM_DETAIL: dict[str, Any] = _fx("phenom", "detail_normal.json")["jobDetail"]["data"]["job"]
SMART_LIST = "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset=0"
PHENOM_POST = "https://jobs.acme.test/widgets"
PHENOM_BOARD = f"{PHENOM_POST}#refineSearch/global/en_global"
PHENOM_SLUG = "jobs.acme.test/global/en_global"
SMART_LISTED: dict[str, Any] = _fx("smartrecruiters", "list_normal.json")["content"][0]
SMART_DETAIL: dict[str, Any] = _fx("smartrecruiters", "detail_normal.json")
WORKDAY_LISTED: dict[str, Any] = _fx("workday", "list_normal.json")["jobPostings"][0]
WORKDAY_INFO: dict[str, Any] = _fx("workday", "detail_normal.json")["jobPostingInfo"]


# ------------------------------------------------------------------ row parsers

@given(field=st.sampled_from(list(AMAZON_ROW)), replacement=_replacements())
def test_amazon_row_field_mutations(field: str, replacement: Any) -> None:
    row = _mutated(AMAZON_ROW, field, replacement)
    if replacement is _MISSING:
        # Only these three refuse on removal; every other missing field parses.
        if field in ("id_icims", "title", "job_path"):
            with pytest.raises((KeyError, ValueError)):
                amazon_parse(row)
        else:
            posting = amazon_parse(row)
            assert posting.provider_posting_id == "9000001"
            assert posting.title == "Senior Platform Engineer"
        return
    if field not in ("id_icims", "title", "job_path", "locations"):
        posting = amazon_parse(row)
        assert posting.provider_posting_id == "9000001"
        assert posting.title == "Senior Platform Engineer"
        return
    try:
        posting = amazon_parse(row)
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(JIBE_ROW)), replacement=_replacements())
def test_jibe_row_field_mutations(field: str, replacement: Any) -> None:
    row = _mutated(JIBE_ROW, field, replacement)
    if replacement is _MISSING:
        if field in ("req_id", "title"):
            with pytest.raises((KeyError, ValueError)):
                jibe_parse(row, "careers.acme.test")
        else:
            posting = jibe_parse(row, "careers.acme.test")
            assert posting.provider_posting_id == "1000001"
            assert posting.title == "Senior Platform Engineer"
        return
    if field not in ("req_id", "title"):
        posting = jibe_parse(row, "careers.acme.test")
        assert posting.provider_posting_id == "1000001"
        assert posting.title == "Senior Platform Engineer"
        return
    try:
        posting = jibe_parse(row, "careers.acme.test")
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(TIKTOK_ROW)), replacement=_replacements())
def test_tiktok_row_field_mutations(field: str, replacement: Any) -> None:
    row = _mutated(TIKTOK_ROW, field, replacement)
    if replacement is _MISSING:
        if field in ("id", "title"):
            with pytest.raises((KeyError, ValueError)):
                tiktok_parse(row)
        else:
            posting = tiktok_parse(row)
            assert posting.provider_posting_id == "9000000000000000001"
            assert posting.title == "Software Engineer, Widgets"
        return
    if field not in ("id", "title"):
        posting = tiktok_parse(row)
        assert posting.provider_posting_id == "9000000000000000001"
        assert posting.title == "Software Engineer, Widgets"
        return
    try:
        posting = tiktok_parse(row)
    except Exception:
        return
    _ok(posting)


@example(field="positionId", replacement="")
@example(field="postingTitle", replacement="\u2028")
@given(field=st.sampled_from(list(APPLE_LISTED)), replacement=_replacements())
def test_apple_listed_field_mutations(field: str, replacement: Any) -> None:
    # An empty positionId mints an empty id; that input is pinned by the xfail below.
    assume(not (field == "positionId" and replacement == ""))
    listed = _mutated(APPLE_LISTED, field, replacement)
    try:
        posting = apple_parse(listed, copy.deepcopy(APPLE_DETAIL))
    except Exception:
        # Refusal is allowed when the mutated field is the id, the slug, or the title
        # with a value that strips to empty; a whitespace-only title counts here.
        title_strips_empty = (
            replacement is _MISSING
            or replacement in (None, "", [], {})
            or (isinstance(replacement, str) and replacement.strip() == "")
        )
        assert field == "positionId" or (
            field == "transformedPostingTitle" and title_strips_empty
        ) or (field == "postingTitle" and title_strips_empty)
        return
    _ok(posting)
    if field != "positionId":
        assert posting.provider_posting_id == "900000002"


@example(field="postingTitle", replacement="")
@given(field=st.sampled_from(list(APPLE_DETAIL)), replacement=_replacements())
def test_apple_detail_field_mutations(field: str, replacement: Any) -> None:
    detail = _mutated(APPLE_DETAIL, field, replacement)
    try:
        posting = apple_parse(copy.deepcopy(APPLE_LISTED), detail)
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(EIGHTFOLD_LISTED)), replacement=_replacements())
def test_eightfold_listed_field_mutations(field: str, replacement: Any) -> None:
    assume(not (field == "id" and replacement == ""))
    listed = _mutated(EIGHTFOLD_LISTED, field, replacement)
    try:
        posting = eightfold_parse("careers.acme.test", listed, copy.deepcopy(EIGHTFOLD_DETAIL))
    except Exception:
        return
    _ok(posting)
    if field != "id":
        assert posting.provider_posting_id == "1000000000001"


@given(field=st.sampled_from(list(EIGHTFOLD_DETAIL)), replacement=_replacements())
def test_eightfold_detail_field_mutations(field: str, replacement: Any) -> None:
    detail = _mutated(EIGHTFOLD_DETAIL, field, replacement)
    try:
        posting = eightfold_parse("careers.acme.test", copy.deepcopy(EIGHTFOLD_LISTED), detail)
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(ORACLE_LISTED)), replacement=_replacements())
def test_oracle_listed_field_mutations(field: str, replacement: Any) -> None:
    assume(not (field == "Id" and replacement == ""))
    listed = _mutated(ORACLE_LISTED, field, replacement)
    try:
        posting = oracle_parse(
            "acme.fa.us2.oraclecloud.com", "CX_1", listed, copy.deepcopy(ORACLE_DETAIL),
        )
    except Exception:
        return
    _ok(posting)
    if field != "Id":
        assert posting.provider_posting_id == "1001"


@given(field=st.sampled_from(list(ORACLE_DETAIL)), replacement=_replacements())
def test_oracle_detail_field_mutations(field: str, replacement: Any) -> None:
    detail = _mutated(ORACLE_DETAIL, field, replacement)
    try:
        posting = oracle_parse(
            "acme.fa.us2.oraclecloud.com", "CX_1", copy.deepcopy(ORACLE_LISTED), detail,
        )
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(PHENOM_LISTED)), replacement=_replacements())
def test_phenom_listed_field_mutations(field: str, replacement: Any) -> None:
    assume(not (field == "jobId" and replacement == ""))
    listed = _mutated(PHENOM_LISTED, field, replacement)
    try:
        posting = phenom_parse(
            listed, copy.deepcopy(PHENOM_DETAIL), "jobs.acme.test", "global", "en_global",
        )
    except Exception:
        return
    _ok(posting)
    if field != "jobId":
        assert posting.provider_posting_id == "100001BR"


@given(field=st.sampled_from(list(PHENOM_LISTED)), replacement=_replacements())
def test_phenom_listed_field_mutations_without_detail(field: str, replacement: Any) -> None:
    assume(not (field == "jobId" and replacement == ""))
    listed = _mutated(PHENOM_LISTED, field, replacement)
    try:
        posting = phenom_parse(listed, None, "jobs.acme.test", "global", "en_global")
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(SMART_LISTED)), replacement=_replacements())
def test_smart_listed_field_mutations(field: str, replacement: Any) -> None:
    assume(not (field == "id" and replacement == ""))
    listed = _mutated(SMART_LISTED, field, replacement)
    try:
        posting = smart_parse(listed, copy.deepcopy(SMART_DETAIL))
    except Exception:
        return
    _ok(posting)
    if field != "id":
        assert posting.provider_posting_id == "744000000000001"


@given(field=st.sampled_from(list(SMART_DETAIL)), replacement=_replacements())
def test_smart_detail_field_mutations(field: str, replacement: Any) -> None:
    detail = _mutated(SMART_DETAIL, field, replacement)
    try:
        posting = smart_parse(copy.deepcopy(SMART_LISTED), detail)
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(WORKDAY_LISTED)), replacement=_replacements())
def test_workday_listed_field_mutations(field: str, replacement: Any) -> None:
    listed = _mutated(WORKDAY_LISTED, field, replacement)
    detail = {"jobPostingInfo": copy.deepcopy(WORKDAY_INFO)}
    try:
        posting = workday_parse("acme.wd5.myworkdayjobs.com", "AcmeCareers", listed, detail)
    except Exception:
        return
    _ok(posting)


@given(field=st.sampled_from(list(WORKDAY_INFO)), replacement=_replacements())
def test_workday_detail_field_mutations(field: str, replacement: Any) -> None:
    info = _mutated(WORKDAY_INFO, field, replacement)
    try:
        posting = workday_parse(
            "acme.wd5.myworkdayjobs.com", "AcmeCareers",
            copy.deepcopy(WORKDAY_LISTED), {"jobPostingInfo": info},
        )
    except Exception:
        return
    _ok(posting)


def test_two_half_title_falls_back_to_the_other_half() -> None:
    listed = _mutated(APPLE_LISTED, "postingTitle", _MISSING)
    assert apple_parse(listed, copy.deepcopy(APPLE_DETAIL)).title == "Sprocket Design Lead"
    listed_ef = _mutated(EIGHTFOLD_LISTED, "name", _MISSING)
    assert eightfold_parse(
        "careers.acme.test", listed_ef, copy.deepcopy(EIGHTFOLD_DETAIL),
    ).title == "Senior Platform Engineer"
    listed_oh = _mutated(ORACLE_LISTED, "Title", _MISSING)
    assert oracle_parse(
        "acme.fa.us2.oraclecloud.com", "CX_1", listed_oh, copy.deepcopy(ORACLE_DETAIL),
    ).title == "Senior Platform Engineer"
    listed_ph = _mutated(PHENOM_LISTED, "title", _MISSING)
    assert phenom_parse(
        listed_ph, copy.deepcopy(PHENOM_DETAIL), "jobs.acme.test", "global", "en_global",
    ).title == "Senior Platform Engineer"
    listed_sr = _mutated(SMART_LISTED, "name", _MISSING)
    assert smart_parse(listed_sr, copy.deepcopy(SMART_DETAIL)).title == "Staff Platform Engineer"
    listed_wd = _mutated(WORKDAY_LISTED, "title", _MISSING)
    # workday detail title is "Senior Platform Engineer" in the capture; listed is the same.
    assert workday_parse(
        "acme.wd5.myworkdayjobs.com", "AcmeCareers", listed_wd,
        {"jobPostingInfo": copy.deepcopy(WORKDAY_INFO)},
    ).title == "Senior Platform Engineer"


def test_workday_detail_may_be_none_or_misshapen() -> None:
    for detail in (None, {}, {"jobPostingInfo": None}, {"jobPostingInfo": 123}):
        posting = workday_parse(
            "acme.wd5.myworkdayjobs.com", "AcmeCareers", copy.deepcopy(WORKDAY_LISTED), detail,
        )
        assert posting.provider_posting_id == "JR1000001-1"
        assert posting.title == "Senior Platform Engineer"
        assert posting.posted_at is None


Parse = Callable[[dict[str, Any]], RawPosting]
_ORACLE_AT = ("acme.fa.us2.oraclecloud.com", "CX_1")
_PHENOM_AT = ("jobs.acme.test", "global", "en_global")
_WORKDAY_AT = ("acme.wd5.myworkdayjobs.com", "AcmeCareers")

# The one or two fields a row cannot do without. Everything else, and every field of the detail
# answer, may go missing and the posting still stands.
REFUSING_FIELDS: list[tuple[str, dict[str, Any], Parse, set[str]]] = [
    ("jibe", JIBE_ROW, lambda r: jibe_parse(r, "careers.acme.test"), {"req_id", "title"}),
    ("tiktok", TIKTOK_ROW, tiktok_parse, {"id", "title"}),
    ("amazon", AMAZON_ROW, amazon_parse, {"id_icims", "title", "job_path"}),
    ("apple", APPLE_LISTED, lambda r: apple_parse(r, APPLE_DETAIL), {"positionId"}),
    ("apple detail", APPLE_DETAIL, lambda r: apple_parse(APPLE_LISTED, r), set()),
    ("eightfold", EIGHTFOLD_LISTED,
     lambda r: eightfold_parse("careers.acme.test", r, EIGHTFOLD_DETAIL), {"id"}),
    ("eightfold detail", EIGHTFOLD_DETAIL,
     lambda r: eightfold_parse("careers.acme.test", EIGHTFOLD_LISTED, r), set()),
    ("oraclehcm", ORACLE_LISTED, lambda r: oracle_parse(*_ORACLE_AT, r, ORACLE_DETAIL), {"Id"}),
    ("oraclehcm detail", ORACLE_DETAIL,
     lambda r: oracle_parse(*_ORACLE_AT, ORACLE_LISTED, r), set()),
    ("phenom", PHENOM_LISTED, lambda r: phenom_parse(r, PHENOM_DETAIL, *_PHENOM_AT), {"jobId"}),
    ("phenom detail", PHENOM_DETAIL,
     lambda r: phenom_parse(PHENOM_LISTED, r, *_PHENOM_AT), set()),
    ("smartrecruiters", SMART_LISTED, lambda r: smart_parse(r, SMART_DETAIL), {"id"}),
    ("smartrecruiters detail", SMART_DETAIL, lambda r: smart_parse(SMART_LISTED, r), set()),
    ("workday", WORKDAY_LISTED,
     lambda r: workday_parse(*_WORKDAY_AT, r, {"jobPostingInfo": WORKDAY_INFO}),
     {"externalPath"}),
    ("workday detail", WORKDAY_INFO,
     lambda r: workday_parse(*_WORKDAY_AT, WORKDAY_LISTED, {"jobPostingInfo": r}), set()),
]


@pytest.mark.parametrize(
    ("base", "parse", "expected"),
    [case[1:] for case in REFUSING_FIELDS],
    ids=[case[0] for case in REFUSING_FIELDS],
)
def test_only_these_missing_fields_refuse_a_row(
    base: dict[str, Any], parse: Parse, expected: set[str]
) -> None:
    refused = set()
    for field in base:
        try:
            _ok(parse(_mutated(base, field, _MISSING)))
        except (KeyError, ValueError):
            refused.add(field)
    assert refused == expected


# ------------------------------------------------------------------ total helpers

def _finite(value: Any) -> bool:
    return not isinstance(value, float) or math.isfinite(value)


@given(value=_json_values())
def test_amazon_total_never_raises_on_finite_values(value: Any) -> None:
    # Infinity and NaN are pinned by the xfail tests below, not excluded silently.
    assume(_finite(value))
    total, censored = amazon_total({"hits": value})
    assert total is None or (type(total) is int and total >= 0)
    assert censored is None or type(censored) is bool
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        assert (total, censored) == (None, None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if int(value) >= 10000:
            assert (total, censored) == (None, True)
        elif int(value) < 10000:
            assert censored is False
            assert total is not None and total >= 0


@given(value=_json_values())
def test_jibe_total_never_raises_on_finite_values(value: Any) -> None:
    assume(_finite(value))
    total = jibe_total({"totalCount": value})
    assert total is None or (type(total) is int and total >= 0)
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        assert total is None


@given(value=_json_values())
def test_tiktok_total_never_raises(value: Any) -> None:
    total = tiktok_total({"count": value})
    assert total is None or (type(total) is int and total >= 0)
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        assert total is None


@given(value=_json_values())
def test_oracle_total_never_raises_on_finite_values(value: Any) -> None:
    assume(_finite(value))
    total = oracle_total({"TotalJobsCount": value})
    assert total is None or (type(total) is int and total >= 0)
    if value is None or isinstance(value, (list, dict)):
        assert total is None


@given(value=_json_values())
def test_workday_stated_total_never_raises_on_finite_values(value: Any) -> None:
    assume(_finite(value))
    total = workday_stated({"total": value})
    assert total is None or (type(total) is int and total >= 0)
    if value is None or isinstance(value, (list, dict)):
        assert total is None


@given(value=_json_values())
def test_workday_posting_count_never_raises_on_finite_values(value: Any) -> None:
    assume(_finite(value))
    count = workday_count(value)
    assert count is None or type(count) is int
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        assert count is None
    elif isinstance(value, (int, float)):
        assert count == int(value)


@given(value=_json_values())
def test_workday_uncapped_total_never_raises_on_finite_values(value: Any) -> None:
    assume(_finite(value))
    total, censored = workday_uncapped({"total": value})
    assert total is None or (type(total) is int and total >= 0)
    assert censored is None or type(censored) is bool


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"hits": 5}, (5, False)),
        ({"hits": 0}, (0, False)),
        ({"hits": -1}, (0, False)),
        ({"hits": 9999}, (9999, False)),
        ({"hits": 10000}, (None, True)),
        ({"hits": 10001}, (None, True)),
        ({"hits": 5.9}, (5, False)),
        ({"hits": None}, (None, None)),
        ({"hits": True}, (None, None)),
        ({"hits": "5"}, (None, None)),
        ({}, (None, None)),
    ],
)
def test_amazon_total_exact_values(payload: dict[str, Any], expected: Any) -> None:
    assert amazon_total(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"totalCount": 5}, 5),
        ({"totalCount": -1}, 0),
        ({"totalCount": 5.9}, 5),
        ({"totalCount": True}, None),
        ({"totalCount": "5"}, None),
        ({}, None),
    ],
)
def test_jibe_total_exact_values(payload: dict[str, Any], expected: Any) -> None:
    assert jibe_total(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"count": 5}, 5),
        ({"count": -1}, 0),
        ({"count": 5.9}, None),
        ({"count": True}, None),
        ({"count": "5"}, None),
        ({}, None),
    ],
)
def test_tiktok_total_exact_values(payload: dict[str, Any], expected: Any) -> None:
    assert tiktok_total(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"TotalJobsCount": 5}, 5),
        ({"TotalJobsCount": -1}, 0),
        ({"TotalJobsCount": "abc"}, None),
        ({"TotalJobsCount": None}, None),
        ({}, None),
    ],
)
def test_oracle_total_exact_values(payload: dict[str, Any], expected: Any) -> None:
    assert oracle_total(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"total": 5}, 5),
        ({"total": -1}, 0),
        ({"total": "abc"}, None),
        ({"total": None}, None),
        ({}, None),
    ],
)
def test_workday_stated_total_exact_values(payload: dict[str, Any], expected: Any) -> None:
    assert workday_stated(payload) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (5, 5),
        (5.9, 5),
        (-1, -1),
        (True, None),
        ("5", None),
        (None, None),
    ],
)
def test_workday_posting_count_exact_values(raw: Any, expected: Any) -> None:
    assert workday_count(raw) == expected


@pytest.mark.xfail(
    strict=True,
    reason="an infinite listed total raises OverflowError instead of failing the board",
)
@respx.mock
def test_phenom_infinite_total_served(tmp_path: Path) -> None:
    payload = copy.deepcopy(_fx("phenom", "list_normal.json"))
    payload["refineSearch"]["totalHits"] = float("inf")
    respx.post(PHENOM_POST).mock(
        return_value=httpx.Response(200, content=json.dumps(payload).encode()),
    )
    snapshot = PhenomProvider().fetch_board(
        _fetcher(tmp_path), _request("phenom", PHENOM_SLUG, PHENOM_BOARD),
    )
    assert snapshot.status == "failed"


@pytest.mark.xfail(
    strict=True,
    reason="an infinite listed total raises OverflowError instead of failing the board",
)
@respx.mock
def test_smart_infinite_total_served(tmp_path: Path) -> None:
    payload = copy.deepcopy(_fx("smartrecruiters", "list_normal.json"))
    payload["totalFound"] = float("inf")
    respx.get(SMART_LIST).mock(
        return_value=httpx.Response(200, content=json.dumps(payload).encode()),
    )
    snapshot = SmartRecruitersProvider().fetch_board(
        _fetcher(tmp_path), _request("smartrecruiters", "acme", SMART_LIST),
    )
    assert snapshot.status == "failed"


def test_workday_uncapped_total_exact_values() -> None:
    assert workday_uncapped({"total": 5}) == (5, False)
    assert workday_uncapped({}) == (None, None)
    assert workday_uncapped({"total": 2000}) == (None, True)
    censored = {
        "total": 2000,
        "facets": [{"facetParameter": "g", "values": [{"count": 3000}]}],
    }
    assert workday_uncapped(censored) == (3000, True)


# ------------------------------------------------------------------ date helpers

ISO_HELPERS: list[tuple[str, Callable[[Any], datetime | None]]] = [
    ("jibe", jibe_posted),
    ("oracle", oracle_posted),
    ("phenom", phenom_posted),
    ("smartrecruiters", smart_posted),
    ("workday", workday_posted),
    ("apple", lambda v: apple_posted({"postDateInGMT": v}, {})),
]


@given(value=_json_values())
@pytest.mark.parametrize("helper_name", [name for name, _ in ISO_HELPERS])
def test_iso_date_helpers_return_naive_or_none(helper_name: str, value: Any) -> None:
    helper = dict(ISO_HELPERS)[helper_name]
    result = helper(value)
    assert result is None or (isinstance(result, datetime) and result.tzinfo is None)


@given(value=_json_values())
def test_amazon_date_helper_returns_naive_or_none(value: Any) -> None:
    result = amazon_posted(value)
    assert result is None or (isinstance(result, datetime) and result.tzinfo is None)


@given(value=_json_values())
def test_eightfold_epoch_helper_returns_naive_or_none(value: Any) -> None:
    result = eightfold_posted(value)
    assert result is None or (isinstance(result, datetime) and result.tzinfo is None)


@pytest.mark.parametrize("helper_name", [name for name, _ in ISO_HELPERS])
def test_iso_date_helpers_read_a_non_utc_offset(helper_name: str) -> None:
    helper = dict(ISO_HELPERS)[helper_name]
    assert helper("2026-09-01T15:30:00+05:30") == datetime(2026, 9, 1, 10, 0)
    assert helper("2026-09-01T05:00:00-05:00") == datetime(2026, 9, 1, 10, 0)
    assert helper("2026-09-01T10:30:00Z") == datetime(2026, 9, 1, 10, 30)


def test_amazon_date_helper_reads_the_human_string() -> None:
    assert amazon_posted("September  4, 2026") == datetime(2026, 9, 4)
    assert amazon_posted("October 12, 2026") == datetime(2026, 10, 12)
    assert amazon_posted("2026-09-01") is None


def test_eightfold_epoch_helper_reads_epoch_seconds() -> None:
    assert eightfold_posted(1788652800) == datetime(2026, 9, 6)
    assert eightfold_posted(0) == datetime(1970, 1, 1)
    assert eightfold_posted(True) is None
    assert eightfold_posted("1788652800") is None


# ------------------------------------------------------------------ known defects

@pytest.mark.parametrize(
    ("payload", "total_fn"),
    [
        ({"hits": float("inf")}, amazon_total),
        ({"totalCount": float("inf")}, jibe_total),
        ({"TotalJobsCount": float("inf")}, oracle_total),
        ({"total": float("inf")}, workday_stated),
    ],
)
@pytest.mark.xfail(
    strict=True,
    reason="an infinite stated total raises OverflowError instead of reading as no total",
)
def test_infinite_total_never_raises(payload: dict[str, Any], total_fn: Any) -> None:
    result = total_fn(payload)
    total = result[0] if isinstance(result, tuple) else result
    assert total is None


@pytest.mark.parametrize(
    ("payload", "total_fn"),
    [
        ({"hits": float("nan")}, amazon_total),
        ({"totalCount": float("nan")}, jibe_total),
    ],
)
@pytest.mark.xfail(
    strict=True,
    reason="a NaN stated total raises ValueError instead of reading as no total",
)
def test_nan_total_never_raises(payload: dict[str, Any], total_fn: Any) -> None:
    result = total_fn(payload)
    total = result[0] if isinstance(result, tuple) else result
    assert total is None


# ------------------------------------------------------------------ served boards

AMAZON_BOARD = (
    "https://www.amazon.jobs/en/search.json?offset=0&result_limit=100"
    "&sort=recent&category%5B%5D=Software%20Development"
)
JIBE_BOARD = "https://careers.acme.test/api/jobs?page=1&limit=100"
TIKTOK_SEARCH = "https://api.lifeattiktok.com/api/v1/public/supplier/search/job/posts"
TIKTOK_BOARD = f"{TIKTOK_SEARCH}#site=tiktok"
APPLE_PAGE1 = "https://jobs.apple.com/en-us/search?location=united-states-USA&page=1"
EIGHTFOLD_HOST = "careers.acme.test"
EIGHTFOLD_BOOT = f"https://{EIGHTFOLD_HOST}/careers"
EIGHTFOLD_SEARCH = f"https://{EIGHTFOLD_HOST}/api/pcsx/search?domain=acme.test&start=0"
ORACLE_HOST = "acme.fa.us2.oraclecloud.com"
ORACLE_SLUG = f"{ORACLE_HOST}/CX_1"
ORACLE_LIST = (
    f"https://{ORACLE_HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    "?onlyData=true&expand=requisitionList.secondaryLocations"
    "&finder=findReqs;siteNumber=CX_1,limit=200,offset=0,sortBy=POSTING_DATES_DESC"
)
WORKDAY_LIST = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/jobs"
WORKDAY_SLUG = "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"

BADROW_KEPT: dict[str, list[str]] = {
    "amazon": ["9000002", "9000003", "9000004", "9000005"],
    "jibe": ["1000002", "1000003", "1000004", "1000005"],
    "tiktok": ["9000000000000000002", "9000000000000000003"],
    "apple": ["900000002", "900000003"],
    "eightfold": ["1000000000002", "1000000000003", "1000000000004"],
    "oraclehcm": ["1002", "1003"],
    "phenom": ["100002BR", "100003BR"],
    "smartrecruiters": ["744000000000002", "744000000000003"],
    "workday": ["JR1000001-1", "JR1000002", "JR1000003"],
}
BADROW_FRAGMENT: dict[str, str] = {
    "amazon": "empty title",
    "jibe": "empty title",
    "tiktok": "empty title",
    "apple": "no transformedPostingTitle",
    "eightfold": "empty title",
    "oraclehcm": "empty title",
    "phenom": "empty title",
    "smartrecruiters": "empty title",
    "workday": "empty title",
}
PROVIDERS = list(BADROW_KEPT)


def _page_bytes(name: str, mode: str) -> bytes:
    if mode == "notjson":
        return b"<html>nope</html>"
    if mode == "empty":
        return b""
    return b"[1, 2]"


def _apple_page(blob: Any) -> bytes:
    payload = json.dumps(json.dumps(blob))
    return (
        "<!DOCTYPE html><html><body><script>window.__staticRouterHydrationData = "
        f"JSON.parse({payload});</script></body></html>"
    ).encode()


def _apple_mock_details(rows: list[dict[str, Any]]) -> None:
    template = _fx("apple", "detail_normal.json")
    seen: set[str] = set()
    for row in rows:
        pid = row.get("positionId")
        slug = row.get("transformedPostingTitle") or ""
        if pid is None or str(pid) in seen or not slug:
            continue
        seen.add(str(pid))
        jobs = dict(template["loaderData"]["jobDetails"]["jobsData"])
        jobs.update({
            "positionId": pid,
            "postingTitle": row.get("postingTitle") or "Detail Title",
            "transformedPostingTitle": slug,
            "jobNumber": pid,
            "locations": row.get("locations") or [],
            "homeOffice": row.get("homeOffice", False),
            "description": "Detail body.",
            "jobSummary": "Detail summary.",
        })
        blob = {
            "loaderData": {
                "root": template["loaderData"]["root"],
                "jobDetails": {"jobsData": jobs, "requestUrl": "", "metaLinks": []},
            },
            "actionData": None,
            "errors": None,
        }
        respx.get(f"https://jobs.apple.com/en-us/details/{pid}/{slug}").mock(
            return_value=httpx.Response(200, content=_apple_page(blob)),
        )


def _eightfold_boot() -> bytes:
    escaped = json.dumps({"domain": "acme.test"}).replace('"', "&#34;")
    return (
        b'<!DOCTYPE html><html><body><code id="pcsx-data">'
        + escaped.encode()
        + b"</code></body></html>"
    )


def _oracle_mock_details(rows: list[dict[str, Any]]) -> None:
    base = _fx("oraclehcm", "detail_normal.json")["items"][0]
    for row in rows:
        if row.get("Id") in (None, ""):
            continue
        item = dict(base)
        item["Id"] = row["Id"]
        item["Title"] = row.get("Title") or ""
        item["PrimaryLocation"] = row.get("PrimaryLocation")
        item["secondaryLocations"] = row.get("secondaryLocations")
        item["WorkplaceTypeCode"] = row.get("WorkplaceTypeCode")
        item["WorkplaceType"] = row.get("WorkplaceType")
        body = {"items": [item], "count": 1, "hasMore": False, "limit": 499, "offset": 0}
        url = (
            f"https://{ORACLE_HOST}/hcmRestApi/resources/latest/"
            f"recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
            f"&finder=ById;Id={row['Id']},siteNumber=CX_1"
        )
        respx.get(url).mock(return_value=httpx.Response(200, json=body))


def _smart_mock_details(rows: list[dict[str, Any]]) -> None:
    base = _fx("smartrecruiters", "detail_normal.json")
    for row in rows:
        if row.get("id") in (None, ""):
            continue
        body = dict(base)
        body["id"] = row["id"]
        body["name"] = row.get("name") or ""
        body["location"] = row.get("location")
        respx.get(
            f"https://api.smartrecruiters.com/v1/companies/acme/postings/{row['id']}",
        ).mock(return_value=httpx.Response(200, json=body))


def _workday_mock_details(rows: list[dict[str, Any]]) -> None:
    base = _fx("workday", "detail_normal.json")
    for row in rows:
        path = row.get("externalPath")
        if not path:
            continue
        info = dict(base["jobPostingInfo"])
        if row.get("title"):
            info["title"] = row["title"]
            info["location"] = row.get("locationsText")
        else:
            info = {}
        respx.get(f"https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers{path}").mock(
            return_value=httpx.Response(200, json={"jobPostingInfo": info}),
        )


def _serve(name: str, tmp_path: Path, mode: str, *, no_id: bool = False) -> BoardSnapshot:
    """`badrow` breaks row 0: its title, or with `no_id` its id."""
    fetcher = _fetcher(tmp_path)
    if name == "amazon":
        provider: Any = AmazonProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("amazon", "normal.json"))
            del payload["jobs"][0]["title"]
            respx.get(AMAZON_BOARD).mock(return_value=httpx.Response(200, json=payload))
        else:
            respx.get(AMAZON_BOARD).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(
            fetcher, _request("amazon", "software-development", AMAZON_BOARD),
        )
    if name == "jibe":
        provider = JibeProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("jibe", "normal.json"))
            del payload["jobs"][0]["data"]["title"]
            respx.get(JIBE_BOARD).mock(return_value=httpx.Response(200, json=payload))
        else:
            respx.get(JIBE_BOARD).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("jibe", "careers.acme.test", JIBE_BOARD))
    if name == "tiktok":
        provider = TikTokProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("tiktok", "normal.json"))
            del payload["data"]["job_post_list"][0]["title"]
            respx.post(TIKTOK_SEARCH).mock(return_value=httpx.Response(200, json=payload))
        else:
            respx.post(TIKTOK_SEARCH).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("tiktok", "tiktok", TIKTOK_BOARD))
    if name == "apple":
        provider = AppleProvider()
        if mode == "badrow":
            blob = copy.deepcopy(_fx("apple", "search_normal.json"))
            rows = blob["loaderData"]["search"]["searchResults"]
            rows[0].update({"positionId": ""} if no_id else {"transformedPostingTitle": ""})
            respx.get(APPLE_PAGE1).mock(
                return_value=httpx.Response(200, content=_apple_page(blob)),
            )
            _apple_mock_details(rows)
        elif mode == "other":
            respx.get(APPLE_PAGE1).mock(
                return_value=httpx.Response(200, content=_apple_page([1, 2])),
            )
        else:
            respx.get(APPLE_PAGE1).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("apple", "united-states", APPLE_PAGE1))
    if name == "eightfold":
        provider = EightfoldProvider()
        respx.get(EIGHTFOLD_BOOT).mock(return_value=httpx.Response(200, content=_eightfold_boot()))
        if mode == "badrow":
            payload = copy.deepcopy(_fx("eightfold", "search_normal.json"))
            rows = payload["data"]["positions"]
            rows[0].update({"id": ""} if no_id else {"name": ""})
            respx.get(EIGHTFOLD_SEARCH).mock(return_value=httpx.Response(200, json=payload))
            for row in rows:
                detail = dict(row)
                detail["publicUrl"] = f"https://{EIGHTFOLD_HOST}{row.get('positionUrl', '')}"
                detail["jobDescription"] = "<p>Body.</p>"
                respx.get(
                    f"https://{EIGHTFOLD_HOST}/api/pcsx/position_details"
                    f"?domain=acme.test&position_id={row['id']}",
                ).mock(return_value=httpx.Response(
                    200,
                    json={"status": 200, "error": {"message": "", "body": ""},
                          "data": detail, "metadata": None},
                ))
        else:
            respx.get(EIGHTFOLD_SEARCH).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("eightfold", EIGHTFOLD_HOST, EIGHTFOLD_BOOT))
    if name == "oraclehcm":
        provider = OracleHCMProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("oraclehcm", "list_normal.json"))
            rows = payload["items"][0]["requisitionList"]
            rows[0].update({"Id": ""} if no_id else {"Title": ""})
            respx.get(ORACLE_LIST).mock(return_value=httpx.Response(200, json=payload))
            _oracle_mock_details(rows)
        else:
            respx.get(ORACLE_LIST).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("oraclehcm", ORACLE_SLUG, ORACLE_LIST))
    if name == "phenom":
        provider = PhenomProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("phenom", "list_normal.json"))
            payload["refineSearch"]["data"]["jobs"][0]["title"] = ""
            rows_by_id = {
                str(r["jobId"]): r
                for r in payload["refineSearch"]["data"]["jobs"]
                if r.get("jobId") is not None
            }
            detail_payload = _fx("phenom", "detail_normal.json")

            def answer(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                if body["ddoKey"] == "jobDetail":
                    out = json.loads(json.dumps(detail_payload))
                    job = out["jobDetail"]["data"]["job"]
                    row = rows_by_id.get(str(body["jobId"]))
                    if row is not None:
                        out["jobDetail"]["data"]["job"] = {
                            **job, **row, "description": job["description"],
                        }
                    return httpx.Response(200, json=out)
                return httpx.Response(200, json=payload)

            respx.post(PHENOM_POST).mock(side_effect=answer)
        else:
            respx.post(PHENOM_POST).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("phenom", PHENOM_SLUG, PHENOM_BOARD))
    if name == "smartrecruiters":
        provider = SmartRecruitersProvider()
        if mode == "badrow":
            payload = copy.deepcopy(_fx("smartrecruiters", "list_normal.json"))
            payload["content"][0].update({"id": ""} if no_id else {"name": ""})
            respx.get(SMART_LIST).mock(return_value=httpx.Response(200, json=payload))
            _smart_mock_details(payload["content"])
        else:
            respx.get(SMART_LIST).mock(
                return_value=httpx.Response(200, content=_page_bytes(name, mode)),
            )
        return provider.fetch_board(fetcher, _request("smartrecruiters", "acme", SMART_LIST))
    provider = WorkdayProvider()
    if mode == "badrow":
        payload = copy.deepcopy(_fx("workday", "list_normal.json"))
        payload["jobPostings"].append(
            {"externalPath": "/job/Nowhere/Untitled_JR1000009", "locationsText": "Remote"},
        )
        payload["total"] = 4
        respx.post(WORKDAY_LIST).mock(return_value=httpx.Response(200, json=payload))
        _workday_mock_details(payload["jobPostings"])
    else:
        respx.post(WORKDAY_LIST).mock(
            return_value=httpx.Response(200, content=_page_bytes(name, mode)),
        )
    return provider.fetch_board(fetcher, _request("workday", WORKDAY_SLUG, WORKDAY_LIST))


@respx.mock
@pytest.mark.parametrize("name", PROVIDERS)
def test_one_bad_row_keeps_every_other_posting(tmp_path: Path, name: str) -> None:
    snapshot = _serve(name, tmp_path, "badrow")
    assert snapshot.status == "partial"
    assert [p.provider_posting_id for p in snapshot.postings] == BADROW_KEPT[name]
    assert snapshot.error is not None
    assert BADROW_FRAGMENT[name] in snapshot.error


@respx.mock
@pytest.mark.parametrize("name", PROVIDERS)
@pytest.mark.parametrize("mode", ["notjson", "other", "empty"])
def test_a_page_that_cannot_be_read_never_completes(
    tmp_path: Path, name: str, mode: str,
) -> None:
    snapshot = _serve(name, tmp_path, mode)
    assert snapshot.status == "failed"
    assert snapshot.postings == []
    assert snapshot.error is not None


@respx.mock
@pytest.mark.parametrize("name", ["apple", "eightfold", "oraclehcm", "smartrecruiters"])
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a row whose id is an empty string is listed and applied under the id ''; "
    "fetch_board skips a row whose id is null or absent",
)
def test_a_row_with_an_empty_id_is_not_listed(tmp_path: Path, name: str) -> None:
    with respx.mock(assert_all_called=False, assert_all_mocked=False):
        snapshot = _serve(name, tmp_path, "badrow", no_id=True)
    assert "" not in snapshot.listed_ids
    assert "" not in {p.provider_posting_id for p in snapshot.postings}
