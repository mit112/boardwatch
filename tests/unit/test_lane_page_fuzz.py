"""Fuzz the discovery-lane page parsers against their authored shapes.

Fields removed, nulled, mistyped, duplicated or truncated must yield the
documented result or the documented typed error, and no page content may
steer a follow-up URL to another host.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from github_lists_shape import listings as github_listings

# Shape fixtures are imported by module name: tests/unit is on sys.path for pytest.
from hiringcafe_shape import search_hits as hiringcafe_hits
from hiringcafe_shape import search_page_html as hiringcafe_page_html
from hypothesis import assume, example, given
from hypothesis import strategies as st
from indeed_shape import DEREFERENCE_HITS, TENANT_SEED_HIT
from indeed_shape import job_dict as indeed_job_dict
from indeed_shape import search_hits as indeed_hits
from indeed_shape import search_response as indeed_response

# JSON-LD shape fixtures.
from jsonld_shape import BROKEN_BLOCK, HIREOLOGY_PAGE, HIREOLOGY_POSTING
from jsonld_shape import page as jsonld_page

# LinkedIn shape helpers.
from linkedin_shape import card_html as linkedin_card_html
from linkedin_shape import card_html_missing_company as linkedin_card_html_missing_company
from linkedin_shape import card_html_missing_title as linkedin_card_html_missing_title
from linkedin_shape import card_html_missing_urn as linkedin_card_html_missing_urn
from linkedin_shape import search_cards as linkedin_cards
from linkedin_shape import search_page_html as linkedin_page_html

from boardwatch.delivery.form_questions import (
    FormQuestion,
    QuestionsUnreadable,
    greenhouse_target,
    parse_questions,
    questions_url,
)
from boardwatch.lanes.github_lists import ListPayloadError, discover, read_listings
from boardwatch.lanes.hiringcafe import (
    SearchPageError as HiringCafeSearchPageError,
)
from boardwatch.lanes.hiringcafe import (
    UnidentifiableHit as HiringCafeUnidentifiableHit,
)
from boardwatch.lanes.hiringcafe import (
    company_name as hiringcafe_company_name,
)
from boardwatch.lanes.hiringcafe import hit_identity as hiringcafe_hit_identity
from boardwatch.lanes.hiringcafe import parse_search_page as hiringcafe_parse
from boardwatch.lanes.hiringcafe import search_urls as hiringcafe_search_urls
from boardwatch.lanes.indeed import SearchPageError as IndeedSearchPageError
from boardwatch.lanes.indeed import UnidentifiableHit as IndeedUnidentifiableHit
from boardwatch.lanes.indeed import company_name as indeed_company_name
from boardwatch.lanes.indeed import employer_slug as indeed_employer_slug
from boardwatch.lanes.indeed import hit_identity as indeed_hit_identity
from boardwatch.lanes.indeed import parse_search_page as indeed_parse
from boardwatch.lanes.indeed import tenant_seed_url as indeed_tenant_seed_url
from boardwatch.lanes.jsonld import NoJobPosting, UnsupportedSeedURL
from boardwatch.lanes.jsonld import body_html as jsonld_body_html
from boardwatch.lanes.jsonld import company_name as jsonld_company_name
from boardwatch.lanes.jsonld import job_posting as jsonld_job_posting
from boardwatch.lanes.jsonld import locations as jsonld_locations
from boardwatch.lanes.jsonld import posted_at as jsonld_posted_at
from boardwatch.lanes.jsonld import raw_posting as jsonld_raw_posting
from boardwatch.lanes.jsonld import seed_identity as jsonld_seed_identity
from boardwatch.lanes.linkedin import SearchPageError as LinkedInSearchPageError
from boardwatch.lanes.linkedin import (
    UnparseableCard,
    card_nodes,
    guest_posting_url,
    job_id_from_view_url,
)
from boardwatch.lanes.linkedin import job_posting_url as linkedin_job_posting_url
from boardwatch.lanes.linkedin import parse_card as linkedin_parse_card
from boardwatch.lanes.linkedin import search_net_url as linkedin_search_net_url
from boardwatch.lanes.linkedin import search_urls as linkedin_search_urls

NASTY_CHARS = "\u2028\u2029\u0085\u00a0\u200b\ufeff\u0301\r\x0b\x0c\U0001f600\x00"
NASTY_TEXT = st.text(
    max_size=24,
    alphabet=st.one_of(st.characters(), st.sampled_from(list(NASTY_CHARS))),
)

JSON_SCALARS: st.SearchStrategy[Any] = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10**6, max_value=10**6),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=12),
)


def _hiringcafe_page(payload_props: dict[str, Any]) -> str:
    payload = {"props": {"pageProps": payload_props}}
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}"
        "</script>"
    )


def _indeed_payload(jobs: list[Any], *, errors: Any = None, cursor: Any = None) -> bytes:
    envelope: dict[str, Any] = {
        "data": {
            "jobSearch": {
                "pageInfo": {"nextCursor": cursor},
                "results": jobs,
            }
        }
    }
    if errors is not None:
        envelope["errors"] = errors
    return json.dumps(envelope).encode()


# ---------------------------------------------------------------------------------------
# hiring.cafe: parse_search_page
# ---------------------------------------------------------------------------------------


def test_hiringcafe_keeps_dict_hits_and_drops_non_dict_rows() -> None:
    hits = hiringcafe_hits()[:3]
    mixed: list[Any] = [hits[0], 7, "junk", None, hits[1], [1, 2], hits[2]]
    page = hiringcafe_parse(hiringcafe_page_html(mixed))
    assert [hit["objectID"] for hit in page.hits] == [hit["objectID"] for hit in hits]
    assert page.hits == hits


def test_hiringcafe_repeated_hit_is_kept_twice_by_the_parser() -> None:
    hit = hiringcafe_hits()[0]
    page = hiringcafe_parse(hiringcafe_page_html([hit, dict(hit)]))
    assert page.hits == [hit, hit]


def test_hiringcafe_empty_hit_list_is_a_readable_page_not_an_error() -> None:
    page = hiringcafe_parse(hiringcafe_page_html([]))
    assert page.hits == []
    assert page.is_last_page is False


def test_hiringcafe_ssr_error_raises_rather_than_reading_as_empty() -> None:
    with pytest.raises(HiringCafeSearchPageError):
        hiringcafe_parse(hiringcafe_page_html(hiringcafe_hits()[:1], error="search down"))


@pytest.mark.parametrize(
    "props",
    [
        {},
        {"ssrHits": None},
        {"ssrHits": "x"},
        {"ssrHits": 7},
        {"ssrHits": {"a": 1}},
    ],
)
def test_hiringcafe_missing_or_mistyped_hits_raise(props: dict[str, Any]) -> None:
    with pytest.raises(HiringCafeSearchPageError):
        hiringcafe_parse(_hiringcafe_page({**props, "ssrError": None}))


def test_hiringcafe_without_next_data_script_raises() -> None:
    with pytest.raises(HiringCafeSearchPageError):
        hiringcafe_parse("<html><body>no payload here</body></html>")


@pytest.mark.parametrize(
    ("flag", "expected"),
    [(True, True), (False, False), ("true", False), (1, False), (None, False)],
)
def test_hiringcafe_last_page_flag_is_true_only_when_explicit(
    flag: Any, expected: bool
) -> None:
    page = hiringcafe_parse(
        _hiringcafe_page({"ssrHits": [], "ssrError": None, "ssrIsLastPage": flag})
    )
    assert page.is_last_page is expected


def test_hiringcafe_last_page_flag_absent_reads_as_not_last() -> None:
    page = hiringcafe_parse(_hiringcafe_page({"ssrHits": [], "ssrError": None}))
    assert page.is_last_page is False


def test_hiringcafe_broken_hit_does_not_cost_its_neighbours() -> None:
    hits = hiringcafe_hits()[:3]
    untouched = hiringcafe_parse(hiringcafe_page_html(hits))
    broken = deepcopy(hits)
    broken[1] = "not a hit"
    page = hiringcafe_parse(hiringcafe_page_html(broken))
    assert page.hits == [untouched.hits[0], untouched.hits[2]]
    assert page.hits[0]["objectID"] == "icims2___acme00___100000"
    assert page.hits[1]["objectID"] == "icims2___acme00___100002"


def test_hiringcafe_identity_falls_back_when_apply_url_is_not_text() -> None:
    hit = dict(hiringcafe_hits()[0])
    for bad in (None, 123, ["x"], {"u": 1}, True):
        candidate = dict(hit, apply_url=bad)
        identity = hiringcafe_hit_identity(candidate)
        assert identity.provider == "hiringcafe"
        assert identity.slug == "icims2:acme00"
        assert identity.posting_id == "icims2___acme00___100000"


def test_hiringcafe_identity_without_coordinates_raises_typed_error() -> None:
    hit = dict(hiringcafe_hits()[0])
    hit["apply_url"] = "https://careers.acme00.test/jobs/4200"
    del hit["source"]
    del hit["board_token"]
    with pytest.raises(HiringCafeUnidentifiableHit):
        hiringcafe_hit_identity(hit)


def test_hiringcafe_company_name_falls_back_to_board_token() -> None:
    hit = dict(hiringcafe_hits()[0])
    hit["enriched_company_data"] = None
    assert hiringcafe_company_name(hit) == "acme00"
    hit["enriched_company_data"] = {"name": "   "}
    assert hiringcafe_company_name(hit) == "acme00"


def test_hiringcafe_search_url_host_survives_a_hostile_facet() -> None:
    facet = "a&b#x/y?z@example.com"
    (url,) = hiringcafe_search_urls([facet])
    parsed = urlparse(url)
    assert parsed.hostname == "hiringcafe.com"
    assert parsed.path == "/"
    state = json.loads(parse_qs(parsed.query)["searchState"][0])
    assert state == {
        "searchQuery": facet,
        "sortBy": "date",
        "dateFetchedPastNDays": 7,
    }
    assert "//evil.example" not in parsed.path


def test_hiringcafe_apply_url_cannot_steer_identity_to_employer_host() -> None:
    hit = dict(hiringcafe_hits()[0])
    hit["apply_url"] = "https://boards.greenhouse.io@example.com/acme/jobs/123"
    identity = hiringcafe_hit_identity(hit)
    assert identity.provider == "hiringcafe"
    assert identity.slug == "icims2:acme00"


@given(offset=st.integers(min_value=0, max_value=4000))
@example(offset=0)
@example(offset=17)
def test_hiringcafe_any_truncation_raises_only_search_page_error(offset: int) -> None:
    page_html = hiringcafe_page_html(hiringcafe_hits()[:3])
    assume(offset <= len(page_html))
    try:
        result = hiringcafe_parse(page_html[:offset])
    except HiringCafeSearchPageError:
        return
    # Fewer hits than the page held would read as a quiet day.
    assert result.hits == hiringcafe_hits()[:3]


# ---------------------------------------------------------------------------------------
# Indeed: parse_search_page / hit_identity
# ---------------------------------------------------------------------------------------


def test_indeed_keeps_dict_jobs_and_drops_junk_results() -> None:
    hits = indeed_hits(3)
    results: list[Any] = [
        {"job": indeed_job_dict(hits[0])},
        {"job": 7},
        "junk",
        {"nojob": 1},
        {"job": indeed_job_dict(hits[1])},
        None,
        {"job": indeed_job_dict(hits[2])},
    ]
    page = indeed_parse(_indeed_payload(results))
    assert [hit["key"] for hit in page.hits] == ["key0000", "key0001", "key0002"]


def test_indeed_empty_results_is_a_readable_page_not_an_error() -> None:
    page = indeed_parse(indeed_response([]).encode())
    assert page.hits == []
    assert page.next_cursor is None


def test_indeed_errors_raise_even_when_data_is_present() -> None:
    hits = indeed_hits(2)
    results = [{"job": indeed_job_dict(hit)} for hit in hits]
    with pytest.raises(IndeedSearchPageError):
        indeed_parse(_indeed_payload(results, errors=[{"message": "BAD_USER_INPUT"}]))


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[1, 2]", b'"text"', b"123", b"null", b'{"data": null}'],
)
def test_indeed_unreadable_envelope_raises(content: bytes) -> None:
    with pytest.raises(IndeedSearchPageError):
        indeed_parse(content)


def test_indeed_cursor_is_kept_only_when_present_as_text() -> None:
    hits = indeed_hits(1)
    results = [{"job": indeed_job_dict(hits[0])}]
    assert indeed_parse(_indeed_payload(results, cursor="cur-9")).next_cursor == "cur-9"
    assert indeed_parse(_indeed_payload(results, cursor="")).next_cursor is None
    assert indeed_parse(_indeed_payload(results, cursor=123)).next_cursor is None
    assert indeed_parse(_indeed_payload(results, cursor=None)).next_cursor is None


def test_indeed_broken_hit_does_not_cost_its_neighbours() -> None:
    hits = indeed_hits(3)
    untouched = indeed_parse(indeed_response(hits).encode())
    payload = json.loads(indeed_response(hits))
    payload["data"]["jobSearch"]["results"][1] = {"job": "broken"}
    page = indeed_parse(json.dumps(payload).encode())
    assert [hit["key"] for hit in page.hits] == ["key0000", "key0002"]
    assert page.hits == [untouched.hits[0], untouched.hits[2]]


def test_indeed_identity_tier2_when_recruit_is_missing_or_mistyped() -> None:
    job = indeed_job_dict(indeed_hits(1)[0])
    for bad_recruit in (None, "junk", {"viewJobUrl": 123}, {"viewJobUrl": None}):
        candidate = dict(job, recruit=bad_recruit)
        identity = indeed_hit_identity(candidate)
        assert identity.provider == "indeed"
        assert identity.slug == "Acme-00"
        assert identity.posting_id == "key0000"
        assert identity.secondhand == frozenset()


def test_indeed_identity_without_key_or_slug_raises_typed_error() -> None:
    job = indeed_job_dict(indeed_hits(1)[0])
    job["key"] = ""
    job["employer"] = {}
    with pytest.raises(IndeedUnidentifiableHit):
        indeed_hit_identity(job)
    job2 = indeed_job_dict(indeed_hits(1)[0])
    job2["employer"] = "junk"
    with pytest.raises(IndeedUnidentifiableHit):
        indeed_hit_identity(job2)


def test_indeed_identity_converges_only_on_a_real_board_host() -> None:
    job = indeed_job_dict(indeed_hits(1)[0])
    job["recruit"] = {
        "viewJobUrl": "https://boards.greenhouse.io@example.com/acme/jobs/123"
    }
    identity = indeed_hit_identity(job)
    assert identity.provider == "indeed"
    assert identity.slug == "Acme-00"
    job["recruit"] = {
        "viewJobUrl": "https://boards.greenhouse.io.evil.example/acme/jobs/123"
    }
    assert indeed_hit_identity(job).provider == "indeed"
    assert indeed_hit_identity(job).slug == "Acme-00"


def test_indeed_dereferenced_hit_keys_under_the_real_provider() -> None:
    identity = indeed_hit_identity(indeed_job_dict(DEREFERENCE_HITS[0]))
    assert identity.provider == "greenhouse"
    assert identity.slug == "vertexsystems"
    assert identity.posting_id == "6000001"
    assert identity.converged is True


def test_indeed_untrusted_view_url_never_becomes_a_tenant_seed() -> None:
    job = indeed_job_dict(indeed_hits(1)[0])
    for url in (
        "https://[broken",
        "https://not a real host/job/1",
        "https://apply.workable.com/j/ABC123",
        "https://boards.greenhouse.io.evil.example/acme/jobs/123\x00x",
    ):
        job["recruit"] = {"viewJobUrl": url}
        assert indeed_tenant_seed_url(job) is None
    job["recruit"] = {"viewJobUrl": TENANT_SEED_HIT.view_job_url}
    assert indeed_tenant_seed_url(job) == "https://careers.example-hcm.com/en/sites/CX_1/job/9601"


def test_indeed_company_name_falls_back_to_employer_key() -> None:
    job = indeed_job_dict(indeed_hits(1)[0])
    job["employer"] = {"name": "", "relativeCompanyPageUrl": "/cmp/Acme-00"}
    assert indeed_company_name(job) == "Acme-00"
    assert indeed_employer_slug(job) == "Acme-00"


@given(offset=st.integers(min_value=0, max_value=6000))
@example(offset=0)
@example(offset=23)
def test_indeed_any_truncation_raises_only_search_page_error(offset: int) -> None:
    content = indeed_response(indeed_hits(3)).encode()
    try:
        result = indeed_parse(content[:offset])
    except IndeedSearchPageError:
        return
    assert [hit["key"] for hit in result.hits] == ["key0000", "key0001", "key0002"]


@given(junk=JSON_SCALARS)
@example(junk=None)
@example(junk=7)
def test_indeed_junk_result_rows_never_break_neighbours(junk: Any) -> None:
    hits = indeed_hits(2)
    results: list[Any] = [
        {"job": indeed_job_dict(hits[0])},
        junk,
        {"job": junk},
        {"job": indeed_job_dict(hits[1])},
    ]
    page = indeed_parse(_indeed_payload(results))
    assert [hit["key"] for hit in page.hits] == ["key0000", "key0001"]


# ---------------------------------------------------------------------------------------
# LinkedIn: card_nodes / parse_card / URL builders
# ---------------------------------------------------------------------------------------


def test_linkedin_broken_middle_card_costs_only_itself() -> None:
    cards = linkedin_cards()[:3]
    untouched = [linkedin_parse_card(node) for node in card_nodes(linkedin_page_html(cards))]
    for breaker in (linkedin_card_html_missing_urn, linkedin_card_html_missing_title, linkedin_card_html_missing_company):
        page_html = (
            "<ul>"
            + linkedin_card_html(cards[0])
            + breaker(cards[1])
            + linkedin_card_html(cards[2])
            + "</ul>"
        )
        nodes = card_nodes(page_html)
        assert len(nodes) == 3
        parsed_first = linkedin_parse_card(nodes[0])
        with pytest.raises(UnparseableCard):
            linkedin_parse_card(nodes[1])
        parsed_last = linkedin_parse_card(nodes[2])
        assert parsed_first == untouched[0]
        assert parsed_last == untouched[2]
        assert parsed_first.job_id == "4010000001"
        assert parsed_last.job_id == "4010000003"


def test_linkedin_missing_location_and_date_still_parse() -> None:
    card = linkedin_cards()[0]
    html = linkedin_card_html(card)
    html = html.replace(
        f'<span class="job-search-card__location">{card.location}</span>', ""
    )
    html = html.replace(
        f'<time class="job-search-card__listdate" datetime="{card.posted_date}">'
        f"{card.posted_date}</time>",
        "",
    )
    parsed = linkedin_parse_card(card_nodes(f"<ul>{html}</ul>")[0])
    assert parsed.job_id == "4010000001"
    assert parsed.location == ""
    assert parsed.posted_date == ""
    assert parsed.company_slug == "acme-00"


def test_linkedin_blank_company_name_text_still_parses_by_slug() -> None:
    card = linkedin_cards()[0]
    html = linkedin_card_html(card).replace(f">{card.company_name}</a>", "></a>")
    parsed = linkedin_parse_card(card_nodes(f"<ul>{html}</ul>")[0])
    assert parsed.company_name == ""
    assert parsed.company_slug == "acme-00"


def test_linkedin_page_without_cards_raises_rather_than_reading_empty() -> None:
    with pytest.raises(LinkedInSearchPageError):
        card_nodes("<ul><li>navigation chrome</li></ul>")
    with pytest.raises(LinkedInSearchPageError):
        card_nodes("")


def test_linkedin_repeated_card_parses_twice() -> None:
    card = linkedin_cards()[0]
    nodes = card_nodes(linkedin_page_html([card, card]))
    assert linkedin_parse_card(nodes[0]) == linkedin_parse_card(nodes[1])
    assert linkedin_parse_card(nodes[0]).job_id == "4010000001"


@given(offset=st.integers(min_value=0, max_value=3000))
@example(offset=0)
@example(offset=31)
def test_linkedin_any_truncation_raises_only_typed_errors(offset: int) -> None:
    page_html = linkedin_page_html(linkedin_cards()[:2])
    try:
        nodes = card_nodes(page_html[:offset])
    except LinkedInSearchPageError:
        return
    for node in nodes:
        try:
            card = linkedin_parse_card(node)
        except UnparseableCard:
            continue
        assert card.job_id.startswith("401000000")
        assert card.company_slug.startswith("acme-")


def test_linkedin_search_url_host_survives_a_hostile_facet() -> None:
    facet = "a&b@c/d?e#f"
    (url,) = linkedin_search_urls([facet])
    parsed = urlparse(url)
    assert parsed.hostname == "www.linkedin.com"
    assert parse_qs(parsed.query)["keywords"] == [facet]
    net = linkedin_search_net_url(facet, "x/y?z&w", 25)
    assert urlparse(net).hostname == "www.linkedin.com"
    params = parse_qs(urlparse(net).query)
    assert params["keywords"] == [facet]
    assert params["location"] == ["x/y?z&w"]


def test_linkedin_guest_url_only_from_a_linkedin_view_url() -> None:
    assert job_id_from_view_url("https://www.linkedin.com/jobs/view/12345") == "12345"
    assert (
        guest_posting_url("https://www.linkedin.com/jobs/view/title-678?x=1")
        == "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/678"
    )
    for url in (
        "https://evil.example/jobs/view/123",
        "https://www.linkedin.com.evil.com/jobs/view/123",
        "https://linkedin.com@example.com/jobs/view/123",
        "not a url at all",
        "https://www.linkedin.com/jobs/view/abc",
    ):
        assert job_id_from_view_url(url) is None
        assert guest_posting_url(url) is None


@given(urn_tail=NASTY_TEXT)
@example(urn_tail="123/../../evil.example/x")
@example(urn_tail="//evil.example")
def test_linkedin_followup_url_host_never_leaves_linkedin(urn_tail: str) -> None:
    assume(":" not in urn_tail)
    url = linkedin_job_posting_url(urn_tail)
    assert urlparse(url).hostname == "www.linkedin.com"
    assert url.startswith("https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/")


# ---------------------------------------------------------------------------------------
# JSON-LD: job_posting discovery and field readers
# ---------------------------------------------------------------------------------------


def test_jsonld_finds_posting_beside_broken_and_other_blocks() -> None:
    page = jsonld_page(
        dict(HIREOLOGY_POSTING),
        extra_blocks=(BROKEN_BLOCK, '{"@type": "BreadcrumbList"}'),
    )
    assert jsonld_job_posting(page)["title"] == "Associate Software Engineer"


def test_jsonld_finds_posting_beside_plain_scripts() -> None:
    html = (
        "<script>var bait = 'JobPosting';</script>"
        + HIREOLOGY_PAGE
        + '<script type="text/javascript">var more = 1;</script>'
    )
    assert jsonld_job_posting(html)["title"] == "Associate Software Engineer"


def test_jsonld_finds_posting_in_a_list_block() -> None:
    listing = [
        {"@type": "BreadcrumbList", "itemListElement": []},
        dict(HIREOLOGY_POSTING, title="Listed Posting"),
    ]
    page = f'<script type="application/ld+json">{json.dumps(listing)}</script>'
    assert jsonld_job_posting(page)["title"] == "Listed Posting"


def test_jsonld_finds_posting_in_a_graph_and_in_a_type_list() -> None:
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "Organization", "name": "Example Tooling Co"},
            dict(HIREOLOGY_POSTING, title="Graphed Posting"),
        ],
    }
    assert jsonld_job_posting(jsonld_page(graph))["title"] == "Graphed Posting"
    typed = dict(HIREOLOGY_POSTING, title="Typed Posting", **{"@type": ["Thing", "JobPosting"]})
    assert jsonld_job_posting(jsonld_page(typed))["title"] == "Typed Posting"


def test_jsonld_several_postings_pick_the_first_in_page_order() -> None:
    first = dict(HIREOLOGY_POSTING, title="First Posting")
    second = dict(HIREOLOGY_POSTING, title="Second Posting")
    two_blocks = (
        f'<script type="application/ld+json">{json.dumps(first)}</script>'
        f'<script type="application/ld+json">{json.dumps(second)}</script>'
    )
    assert jsonld_job_posting(two_blocks)["title"] == "First Posting"
    graphed = {"@graph": [first, second]}
    assert jsonld_job_posting(jsonld_page(graphed))["title"] == "First Posting"
    listed = f'<script type="application/ld+json">{json.dumps([second, first])}</script>'
    assert jsonld_job_posting(listed)["title"] == "Second Posting"


@pytest.mark.parametrize(
    "html",
    [
        "<html><body>plain page, no structured data</body></html>",
        '<script type="application/ld+json">{broken json</script>',
        "",
    ],
)
def test_jsonld_page_without_a_readable_posting_raises_typed_error(html: str) -> None:
    with pytest.raises(NoJobPosting):
        jsonld_job_posting(html)


@pytest.mark.parametrize(
    "bad_type",
    [None, 123, "jobposting", "JobPosting ", ["jobposting"], ["Thing"]],
)
def test_jsonld_non_exact_type_is_not_a_posting(bad_type: Any) -> None:
    posting = dict(HIREOLOGY_POSTING, **{"@type": bad_type})
    with pytest.raises(NoJobPosting):
        jsonld_job_posting(jsonld_page(posting))


@given(offset=st.integers(min_value=0, max_value=4000))
@example(offset=0)
@example(offset=41)
def test_jsonld_any_truncation_raises_only_no_job_posting(offset: int) -> None:
    try:
        posting = jsonld_job_posting(HIREOLOGY_PAGE[:offset])
    except NoJobPosting:
        return
    assert posting["title"] == "Associate Software Engineer"


def test_jsonld_body_reader_drops_sentinels_blanks_and_mistyped_fields() -> None:
    poster: dict[str, Any] = {
        "description": "<p>Real body here.</p>",
        "responsibilities": "UNAVAILABLE",
        "qualifications": 123,
    }
    assert jsonld_body_html(poster) == "<p>Real body here.</p>"
    assert jsonld_body_html({"description": "UNAVAILABLE"}) == ""
    assert jsonld_body_html({"description": None}) == ""
    assert jsonld_body_html({}) == ""


def test_jsonld_scalar_readers_tolerate_mistyped_fields() -> None:
    assert jsonld_posted_at({"datePosted": 123}) is None
    assert jsonld_posted_at({"datePosted": ["2026-01-01"]}) is None
    assert jsonld_posted_at({"datePosted": "not a date"}) is None
    assert jsonld_locations({"jobLocation": 123}) == []
    assert jsonld_locations({"jobLocation": "Austin"}) == []
    assert jsonld_locations({"jobLocation": {"address": 123}}) == []
    assert jsonld_locations({"jobLocation": None}) == []
    assert jsonld_company_name({"hiringOrganization": 123}, fallback="tenant") == "tenant"
    assert jsonld_company_name({"hiringOrganization": None}, fallback="tenant") == "tenant"
    assert jsonld_company_name({}, fallback="tenant") == "tenant"
    assert jsonld_company_name({"hiringOrganization": "  Acme Co  "}, fallback="t") == "Acme Co"


def test_jsonld_posting_url_on_the_page_never_steers_the_stored_url() -> None:
    seed = jsonld_seed_identity(
        "https://careers.hireology.com/exampletenant/2855936/description", 7
    )
    posting = dict(HIREOLOGY_POSTING, url="https://evil.example/steal-this-lead")
    raw = jsonld_raw_posting(posting, seed, "body text")
    assert raw.url == "https://careers.hireology.com/exampletenant/2855936/description"
    assert urlparse(raw.url).hostname == "careers.hireology.com"
    assert raw.provider_posting_id == "2855936"


def test_jsonld_seed_identity_refuses_evil_hosts() -> None:
    for url in (
        "https://evil.example/jobs/1",
        "https://careers.hireology.com@example.com/tenant/123/description",
        "https://sub.careers.hireology.com/tenant/123/description",
        "https://notapplytojob.com/apply/ABC123/title",
        "https://newco.applytojob.com@example.com/apply/ABC123/title",
    ):
        with pytest.raises(UnsupportedSeedURL):
            jsonld_seed_identity(url, 1)


def test_jsonld_seed_identity_host_is_the_catalog_host() -> None:
    seed = jsonld_seed_identity(
        "https://newco.applytojob.com/apply/ABC123/title", 3
    )
    assert urlparse(seed.url).hostname == "newco.applytojob.com"
    assert seed.slug == "newco"
    assert seed.posting_id == "ABC123"


# ---------------------------------------------------------------------------------------
# Greenhouse form questions: parse_questions
# ---------------------------------------------------------------------------------------


def _questions_payload(questions: Any) -> bytes:
    return json.dumps({"questions": questions}).encode()


def test_form_questions_happy_path_and_null_form() -> None:
    payload = _questions_payload(
        [
            {
                "label": "Are you a US citizen?",
                "description": "<p>Answer honestly.</p>",
                "fields": [{"values": [{"label": "Yes"}, {"label": "No"}]}],
            },
            {"label": "Plain question?", "description": None, "fields": []},
        ]
    )
    assert parse_questions(payload) == (
        FormQuestion("Are you a US citizen?", "<p>Answer honestly.</p>", ("Yes", "No")),
        FormQuestion("Plain question?", None, ()),
    )
    assert parse_questions(_questions_payload(None)) == ()
    assert parse_questions(b"{}") == ()


def test_form_questions_compliance_block_stays_excluded() -> None:
    payload = json.dumps(
        {
            "compliance": [{"label": "Are you a US citizen?", "description": "EEO"}],
            "questions": [],
        }
    ).encode()
    assert parse_questions(payload) == ()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"[1, 2]",
        b'"text"',
        _questions_payload("x"),
        _questions_payload({"a": 1}),
        _questions_payload([7]),
        _questions_payload([{"label": None, "description": "x"}]),
        _questions_payload([{"label": 123, "description": "x"}]),
        _questions_payload([{"label": "Q", "description": 123}]),
        _questions_payload([{"description": "x"}]),
        _questions_payload([{"label": "Q", "fields": "x"}]),
        _questions_payload([{"label": "Q", "fields": [7]}]),
    ],
)
def test_form_questions_unreadable_payloads_raise_typed_error(content: bytes) -> None:
    with pytest.raises(QuestionsUnreadable):
        parse_questions(content)


def test_form_questions_one_bad_question_raises_rather_than_skipping() -> None:
    payload = _questions_payload(
        [
            {"label": "Good one?", "description": None, "fields": []},
            {"label": None, "description": None},
            {"label": "Good two?", "description": None, "fields": []},
        ]
    )
    with pytest.raises(QuestionsUnreadable):
        parse_questions(payload)


def test_form_questions_description_may_be_absent() -> None:
    assert parse_questions(_questions_payload([{"label": "Q?"}])) == (
        FormQuestion("Q?", None, ()),
    )


def test_form_questions_option_labels_keep_only_text_labels() -> None:
    payload = _questions_payload(
        [
            {
                "label": "Pick?",
                "description": None,
                "fields": [
                    {"values": [{"label": "Yes"}, 7, {"label": 5}, {"other": 1}]}
                ],
            }
        ]
    )
    assert parse_questions(payload)[0].options == ("Yes",)


def test_form_questions_greenhouse_target_and_url_keep_their_host() -> None:
    assert greenhouse_target("https://boards.greenhouse.io/acme/jobs/123") == ("acme", "123")
    for url in (
        "https://boards.greenhouse.io@example.com/acme/jobs/123",
        "https://evil.greenhouse.io/acme/jobs/123",
        "https://jobs.lever.co/acme/abc",
        "not a url",
        "",
        None,
    ):
        assert greenhouse_target(url) is None
    built = questions_url("acme", "123")
    assert built == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123?questions=true"
    assert urlparse(built).hostname == "boards-api.greenhouse.io"
    hostile = questions_url("../../evil.example", "123")
    assert urlparse(hostile).hostname == "boards-api.greenhouse.io"


@given(offset=st.integers(min_value=0, max_value=600))
@example(offset=0)
@example(offset=13)
def test_form_questions_any_truncation_raises_only_typed_error(offset: int) -> None:
    content = _questions_payload(
        [{"label": "Are you a US citizen?", "description": "<p>x</p>", "fields": []}]
    )
    try:
        result = parse_questions(content[:offset])
    except QuestionsUnreadable:
        return
    assert result == (FormQuestion("Are you a US citizen?", "<p>x</p>", ()),)


@given(label=NASTY_TEXT)
@example(label="Are you a US citizen?")
def test_form_questions_arbitrary_label_text_round_trips(label: str) -> None:
    assume("\x00" not in label)
    result = parse_questions(_questions_payload([{"label": label, "description": None}]))
    assert result == (FormQuestion(label, None, ()),)


# ---------------------------------------------------------------------------------------
# GitHub lists: read_listings / discover
# ---------------------------------------------------------------------------------------


def test_github_read_listings_drops_non_records_and_keeps_records() -> None:
    assert read_listings(b'[1, "x", null, {"a": 1}, [1], {"b": 2}]') == [
        {"a": 1},
        {"b": 2},
    ]
    assert read_listings(b"[]") == []


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b'{"a": 1}', b'"text"', b"123", b"null", b"[{}"],
)
def test_github_unreadable_listings_raise_typed_error(content: bytes) -> None:
    with pytest.raises(ListPayloadError):
        read_listings(content)


def test_github_empty_list_is_readable_and_distinct_from_unreadable() -> None:
    discovery = discover({"repo": []})
    assert discovery.candidates == ()
    assert discovery.census.records == 0
    assert discovery.census.matched == 0


def test_github_broken_row_does_not_cost_its_neighbours() -> None:
    rows = github_listings("S1")
    untouched = discover({"S1": rows})
    broken = deepcopy(rows)
    for index, row in enumerate(broken):
        if row.get("url") == "https://job-boards.greenhouse.io/acme34/jobs/4446":
            broken[index] = dict(row, url=None)
            break
    damaged = discover({"S1": broken})
    expected = tuple(c for c in untouched.candidates if c.slug != "acme34")
    assert damaged.candidates == expected
    assert damaged.census.records == untouched.census.records
    assert damaged.census.no_url == untouched.census.no_url + 1
    assert damaged.census.matched == untouched.census.matched - 1


def test_github_inactive_and_mistyped_rows_are_counted_not_matched() -> None:
    rows = github_listings("S1")[:1]
    good_url = rows[0]["url"]
    for bad_active in ("yes", 1, None, "true"):
        discovery = discover({"S1": [dict(rows[0], active=bad_active)]})
        assert discovery.census.inactive == 1
        assert discovery.candidates == ()
    for bad_url in (123, None, ["x"], {"x": 1}, True, "", "   "):
        discovery = discover({"S1": [dict(rows[0], url=bad_url)]})
        assert discovery.census.no_url == 1
        assert discovery.candidates == ()
    assert discover({"S1": [dict(rows[0], url=good_url)]}).census.matched == 1


def test_github_repeated_row_counts_records_without_new_boards() -> None:
    rows = github_listings("S1")
    greenhouse_row = next(
        row for row in rows if row.get("url", "").startswith("https://jobs.smartrecruiters.com/")
    )
    discovery = discover({"S1": [greenhouse_row] * 3})
    assert discovery.census.records == 3
    assert discovery.census.matched == 3
    assert len(discovery.candidates) == 1
    assert discovery.candidates[0].records == 3
    assert discovery.candidates[0].slug == "acme03"


def test_github_blank_company_name_falls_back_to_the_slug() -> None:
    rows = github_listings("S1")
    greenhouse_row = next(
        row for row in rows if row.get("url", "").startswith("https://jobs.smartrecruiters.com/")
    )
    for blank in (None, "", "   "):
        discovery = discover({"S1": [dict(greenhouse_row, company_name=blank)]})
        assert discovery.candidates[0].name == "acme03"


def test_github_evil_url_shapes_yield_no_candidate() -> None:
    for url in (
        "https://job-boards.greenhouse.io@example.com/acme02/jobs/1",
        "https://evil.example/?next=https://job-boards.greenhouse.io/acme02/jobs/1",
        "https://[broken",
        "https://job-boards.greenhouse.io]/acme02/jobs/1",
    ):
        discovery = discover({"S1": [{"active": True, "url": url, "company_name": "X Co"}]})
        assert discovery.candidates == ()
        assert discovery.census.unparseable_url == 1


@given(offset=st.integers(min_value=0, max_value=4000))
@example(offset=0)
@example(offset=19)
def test_github_any_truncation_raises_only_list_payload_error(offset: int) -> None:
    content = json.dumps(github_listings("S1")[:2]).encode()
    try:
        records = read_listings(content[:offset])
    except ListPayloadError:
        return
    assert records == json.loads(content)


@given(name=NASTY_TEXT)
@example(name="Acme Co")
def test_github_arbitrary_employer_name_keeps_the_board(name: str) -> None:
    assume("\x00" not in name)
    rows = github_listings("S1")
    smartrecruiters_row = next(
        row
        for row in rows
        if str(row.get("url", "")).startswith("https://jobs.smartrecruiters.com/")
    )
    discovery = discover({"S1": [dict(smartrecruiters_row, company_name=name)]})
    assert discovery.census.matched == 1
    assert len(discovery.candidates) == 1
    assert discovery.candidates[0].provider == "smartrecruiters"
    assert discovery.candidates[0].slug == "acme03"
