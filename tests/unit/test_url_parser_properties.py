"""Property and fuzz tests for the board, posting and seed URL parsers."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from boardwatch.core.board_urls import (
    UnknownBoardURL,
    UnregisteredBoardHost,
    is_seedable_url,
    parse_board_target,
)
from boardwatch.core.normalize import normalize_url
from boardwatch.lanes.dereference import (
    PostingTarget,
    UnresolvablePostingURL,
    parse_posting_target,
)
from boardwatch.providers import adp, apple, eightfold, oraclehcm, phenom, smartrecruiters, workday
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.store.seed_queries import UnroutableSeedURL, seed_host

# --------------------------------------------------------------------------
# Shared pieces: real tokens folded together with noise, so the inputs reach
# the parsers instead of dying at the first check.
# --------------------------------------------------------------------------

_LINE_BREAKS: tuple[str, ...] = ("\u2028", "\u2029", "\u0085", "\u00a0", "\r", "\n")
_ZERO_WIDTH: tuple[str, ...] = ("\u200b", "\ufeff")
_EXTRA: tuple[str, ...] = (
    *_LINE_BREAKS,
    *_ZERO_WIDTH,
    "\u0301",
    "\x0b",
    "\x0c",
    "\x00",
    "\x1f",
    "\x7f",
    " ",
    "\t",
    "%",
    "%zz",
    "%2e",
    "%26",
    "%3d",
    "[",
    "]",
    "@",
    "\\",
    "😀",
    "é",
)

_HOST_PIECES: tuple[str, ...] = (
    "boards.greenhouse.io",
    "acme.wd5.myworkdayjobs.com",
    "acme.fa.us2.oraclecloud.com",
    "acme.eightfold.ai",
    "example.com",
    "notmyworkdayjobs.com",
    "boards.greenhouse.io.example.com",
    "tést.example.com",
    "a_b.example.com",
    "127.0.0.1",
    "-bad.example.com",
    "bad-.example.com",
    "bad..example.com",
    ".example.com",
    "example.com.",
    "example.com..",
    "%41.example.com",
    "exam ple.com",
    "exam\x00ple.com",
    "",
)
_PATH_PIECES: tuple[str, ...] = (
    "acme",
    "AcmeCareers",
    "CX_1",
    "en-US",
    "en",
    "job",
    "jobs",
    "JR1000001",
    "1001",
    "apply",
    "",
    "%zz",
    "ac\x00me",
    "a b",
    "café",
    "😀",
)


def _join_url(host: str, path: str, suffix: str) -> str:
    return f"https://{host}/{path}{suffix}"


_url_noise: st.SearchStrategy[str] = st.builds(
    _join_url,
    st.sampled_from(_HOST_PIECES),
    st.sampled_from(_PATH_PIECES),
    st.sampled_from(("", "?x=1", "#frag", "/", ":443", ":99999", ":abc", ":0", "@")),
)

_path_noise: st.SearchStrategy[str] = st.builds(
    lambda host, segs: "https://" + host + "/" + "/".join(segs),
    st.sampled_from(_HOST_PIECES[:12]),
    st.lists(st.sampled_from(_PATH_PIECES), min_size=1, max_size=5),
)

_text_noise: st.SearchStrategy[str] = st.one_of(
    _url_noise,
    _path_noise,
    st.text(alphabet=st.characters(max_codepoint=0x2FFF), max_size=40),
)

_char_injection: st.SearchStrategy[str] = st.builds(
    lambda base, tok, pos: base[:pos] + tok + base[pos:],
    st.sampled_from(
        (
            "https://boards.greenhouse.io/acme/jobs/123",
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/Eng_JR1",
            "https://newco.applytojob.com/apply/GHI/Title",
            "https://www.example.com/x?id=1&jid=2&utm_source=x",
        )
    ),
    st.sampled_from(_EXTRA),
    st.integers(min_value=0, max_value=60),
)


# --------------------------------------------------------------------------
# 1. parse_board_target never escapes with anything but UnknownBoardURL
# --------------------------------------------------------------------------


@given(value=_text_noise)
def test_board_target_only_raises_unknown_board_url(value: str) -> None:
    try:
        result = parse_board_target(value)
    except UnknownBoardURL:
        return
    assert isinstance(result, tuple)
    assert len(result) == 2
    provider, slug = result
    assert provider in PROVIDER_NAMES
    assert isinstance(slug, str) and slug


@pytest.mark.parametrize(
    "value",
    [
        "https://[broken/x",
        "https://a.test:99999/x",
        "https://a.test:abc/x",
        "https://boards.greenhouse.io../acme",
        "https://.boards.greenhouse.io/acme",
        "https://boards..greenhouse.io/acme",
        "greenhouse:",
        "greenhouse:acme/jobs",
        "workday:not-a-triple",
        "x" * 300,
        "https://%41.greenhouse.io/acme",
        "https://",
        "not a url at all",
        "https://-leading-hyphen.test/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "adam:acme",
        "",
        "   ",
        "https://exam ple.com/x",
    ],
)
def test_board_target_rejects_hostile_shapes_with_exact_class(value: str) -> None:
    with pytest.raises(UnknownBoardURL) as caught:
        parse_board_target(value)
    assert type(caught.value) is UnknownBoardURL


def test_board_target_bad_port_takes_base_class_not_the_subclass() -> None:
    with pytest.raises(UnknownBoardURL) as caught:
        parse_board_target("https://a.test:99999/x")
    assert not isinstance(caught.value, UnregisteredBoardHost)


@pytest.mark.parametrize(
    "value",
    [
        "https://careers.hireology.com/hireology2/2855936/description",
        "https://tést.example-hcm.com/en/sites/CX_1/job/9601",
    ],
)
def test_board_target_unregistered_well_formed_host_takes_subclass(value: str) -> None:
    with pytest.raises(UnregisteredBoardHost):
        parse_board_target(value)


# --------------------------------------------------------------------------
# 2. Round trip per provider; one trailing dot, case, slash, query and
#    fragment do not change the answer
# --------------------------------------------------------------------------

# (board URL, expected (provider, slug), qualified form)
_ROUND_TRIPS: tuple[tuple[str, tuple[str, str], str], ...] = (
    (
        "https://boards.greenhouse.io/acme",
        ("greenhouse", "acme"),
        "greenhouse:acme",
    ),
    ("https://jobs.lever.co/globex", ("lever", "globex"), "lever:globex"),
    ("https://jobs.ashbyhq.com/initech", ("ashby", "initech"), "ashby:initech"),
    (
        "https://apply.workable.com/acme/j/AAAA111111",
        ("workable", "acme"),
        "workable:acme",
    ),
    (
        "https://jobs.smartrecruiters.com/acme/12308096-title",
        ("smartrecruiters", "acme"),
        "smartrecruiters:acme",
    ),
    (
        "https://acme.wd5.myworkdayjobs.com/AcmeCareers",
        ("workday", "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"),
        "workday:acme.wd5.myworkdayjobs.com/acme/AcmeCareers",
    ),
    (
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
        ("oraclehcm", "acme.fa.us2.oraclecloud.com/CX_1"),
        "oraclehcm:acme.fa.us2.oraclecloud.com/CX_1",
    ),
    (
        # the slug is the host, not a path segment standing in for it
        "https://acme.eightfold.ai/careers",
        ("eightfold", "acme.eightfold.ai"),
        "eightfold:acme.eightfold.ai",
    ),
    (
        "https://lifeattiktok.com/search/123",
        ("tiktok", "tiktok"),
        "tiktok:tiktok",
    ),
    (
        "https://joinbytedance.com/search/123",
        ("tiktok", "bytedance"),
        "tiktok:bytedance",
    ),
    (
        "greenhouse:acme",
        ("greenhouse", "acme"),
        "greenhouse:acme",
    ),
    (
        "https://boards.greenhouse.io/acme/jobs/6000001",
        ("greenhouse", "acme"),
        "greenhouse:acme",
    ),
)


@pytest.mark.parametrize(("url", "expected", "qualified"), _ROUND_TRIPS)
def test_board_url_round_trips_and_matches_the_qualified_form(
    url: str, expected: tuple[str, str], qualified: str
) -> None:
    assert parse_board_target(url) == expected
    assert parse_board_target(qualified) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://BOARDS.GREENHOUSE.IO/acme", ("greenhouse", "acme")),
        ("https://boards.greenhouse.io./acme", ("greenhouse", "acme")),
        ("https://boards.greenhouse.io/acme/", ("greenhouse", "acme")),
        ("https://boards.greenhouse.io/acme?utm_source=x#frag", ("greenhouse", "acme")),
        (
            "https://ACME.WD5.MYWORKDAYJOBS.COM/AcmeCareers",
            ("workday", "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"),
        ),
        (
            "https://acme.wd5.myworkdayjobs.com./AcmeCareers",
            ("workday", "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"),
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/",
            ("workday", "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"),
        ),
        (
            "https://acme.fa.us2.oraclecloud.com./hcmUI/CandidateExperience/en/sites/CX_1",
            ("oraclehcm", "acme.fa.us2.oraclecloud.com/CX_1"),
        ),
        (
            "https://ACME.EIGHTFOLD.AI/careers",
            ("eightfold", "acme.eightfold.ai"),
        ),
        (
            "https://acme.eightfold.ai./careers?x=1#frag",
            ("eightfold", "acme.eightfold.ai"),
        ),
        (
            "https://LIFEATTIKTOK.COM/search/123",
            ("tiktok", "tiktok"),
        ),
        (
            "https://www.lifeattiktok.com/search/123",
            ("tiktok", "tiktok"),
        ),
        # scheme-less pastes are accepted for a human paste
        ("boards.greenhouse.io/acme", ("greenhouse", "acme")),
        ("acme.wd5.myworkdayjobs.com/AcmeCareers", ("workday", "acme.wd5.myworkdayjobs.com/acme/AcmeCareers")),
    ],
)
def test_decorations_do_not_change_the_board_target(
    url: str, expected: tuple[str, str]
) -> None:
    assert parse_board_target(url) == expected


# Providers whose slug is a closed catalog token get no board URL at all:
# amazon and apple declare slug_from_path -> None, so every URL raises with help.
@pytest.mark.parametrize(
    "value",
    [
        "https://www.amazon.jobs/en/search",
        "https://jobs.apple.com/en-us/search",
        "https://jobs.apple.com/en-us/details/200123456789/title",
    ],
)
def test_catalog_token_providers_have_no_board_url(value: str) -> None:
    with pytest.raises(UnknownBoardURL) as caught:
        parse_board_target(value)
    assert type(caught.value) is UnknownBoardURL


# phenom and jibe live on the employer's own domain, so no URL names them.
@pytest.mark.parametrize(
    "value",
    [
        "https://jobs.acme.test/global/en/job/100001BR",
        "https://careers.acme.test/jobs/123",
    ],
)
def test_custom_domain_providers_have_no_paste_host(value: str) -> None:
    with pytest.raises(UnregisteredBoardHost):
        parse_board_target(value)


# --------------------------------------------------------------------------
# 3. Label boundary
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "https://notmyworkdayjobs.com/acme/AcmeCareers",
        "https://notoraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
        "https://noteightfold.ai/careers",
        "https://evilboards.greenhouse.io/acme",
        "https://notjobs.lever.co/acme",
    ],
)
def test_host_that_only_ends_with_a_registered_suffix_never_matches(value: str) -> None:
    with pytest.raises(UnregisteredBoardHost):
        parse_board_target(value)


@pytest.mark.parametrize(
    "value",
    [
        "https://boards.greenhouse.io.example.com/acme",
        "https://acme.wd5.myworkdayjobs.com.evil.com/AcmeCareers",
        "https://acme.eightfold.ai.evil.com/careers",
    ],
)
def test_registered_host_as_a_subdomain_never_matches(value: str) -> None:
    with pytest.raises(UnregisteredBoardHost):
        parse_board_target(value)


def test_suffix_matches_with_a_real_label_in_front() -> None:
    assert parse_board_target("https://x.myworkdayjobs.com/acme/AcmeCareers") == (
        "workday",
        "x.myworkdayjobs.com/x/acme",
    )
    assert parse_board_target("https://x.eightfold.ai/careers") == (
        "eightfold",
        "x.eightfold.ai",
    )


# --------------------------------------------------------------------------
# 4. is_seedable_url, and seed_host as the routing half of the same gate
# --------------------------------------------------------------------------


@given(value=_text_noise)
@example(value="https://tenant.applytojob.com/apply")
@example(value="https://tenant..applytojob.com/apply")
@example(value="https://[broken/x")
def test_seedable_never_raises(value: str) -> None:
    assert isinstance(is_seedable_url(value), bool)


_SEEDABLE_REJECTS: tuple[tuple[str, str], ...] = (
    ("no scheme", "tenant.applytojob.com/apply"),
    ("provider slug form", "acme:xyz"),
    ("port out of range", "https://tenant.applytojob.com:99999/apply"),
    ("port not numeric", "https://tenant.applytojob.com:abc/apply"),
    ("other scheme", "ftp://tenant.applytojob.com/apply"),
    ("no hostname", "https:///apply"),
    ("empty host with port", "https://:443/apply"),
    ("space", "https://tenant.applytojob.com/apply With Space"),
    ("tab", "https://tenant.applytojob.com/apply\tX"),
    ("newline", "https://tenant.applytojob.com/apply\nX"),
    ("carriage return", "https://tenant.applytojob.com/apply\rX"),
    ("vertical tab", "https://tenant.applytojob.com/apply\x0bX"),
    ("form feed", "https://tenant.applytojob.com/apply\x0cX"),
    ("NUL", "https://tenant.applytojob.com/apply\x00X"),
    ("C0 control", "https://tenant.applytojob.com/apply\x1fX"),
    ("DEL", "https://tenant.applytojob.com/apply\x7fX"),
    ("line separator", "https://tenant.applytojob.com/apply\u2028X"),
    ("paragraph separator", "https://tenant.applytojob.com/apply\u2029X"),
    ("next line", "https://tenant.applytojob.com/apply\u0085X"),
    ("no-break space", "https://tenant.applytojob.com/apply\u00a0X"),
    ("space in host", "https://ten ant.applytojob.com/apply"),
    ("extra trailing dot", "https://tenant.applytojob.com../apply"),
    ("empty label", "https://tenant..applytojob.com/apply"),
    ("leading empty label", "https://.tenant.applytojob.com/apply"),
    ("ipv4 literal", "https://127.0.0.1/apply"),
    ("ipv6 literal", "https://[::1]/apply"),
    ("unbalanced bracket", "https://[broken/apply"),
    ("leading hyphen label", "https://-tenant.applytojob.com/apply"),
    ("trailing hyphen label", "https://tenant-.applytojob.com/apply"),
    ("overlong label", "https://" + "a" * 64 + ".applytojob.com/apply"),
    ("percent in host", "https://tenant%2eapplytojob.com/apply"),
    ("empty string", ""),
    ("bare scheme", "https://"),
)


@pytest.mark.parametrize(("label", "value"), _SEEDABLE_REJECTS)
def test_seedable_rejects_every_documented_class(label: str, value: str) -> None:
    assert is_seedable_url(value) is False


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("explicit 443", "https://newco.applytojob.com:443/apply"),
        ("single root dot", "https://other.applytojob.com./apply"),
        ("IDN host", "https://tést.applytojob.com/apply"),
        ("plain host", "https://tenant.applytojob.com/apply/GHI/Title"),
        ("underscore label", "https://a_b.example.com/x"),
        ("punycode host", "https://xn--tst-qla.example.com/x"),
    ],
)
def test_seedable_passes_the_three_documented_forms(label: str, value: str) -> None:
    assert is_seedable_url(value) is True


@given(base=st.sampled_from(_LINE_BREAKS + ("\x0b", "\x0c", "\x00", "\x1f", "\x7f", " ", "\t")), pos=st.integers(min_value=0, max_value=10))
def test_seedable_rejects_injected_controls_wherever_they_land(base: str, pos: int) -> None:
    url = "https://tenant.applytojob.com/apply/GHI"[:pos] + base + "https://tenant.applytojob.com/apply/GHI"[pos:]
    # the injected character replaces nothing, so a space or control anywhere poisons the whole value
    assert is_seedable_url(url) is False


@given(value=_text_noise)
@example(value="%A")
def test_seed_host_only_raises_the_typed_error(value: str) -> None:
    try:
        host = seed_host(value)
    except UnroutableSeedURL:
        return
    assert isinstance(host, str) and host
    # a percent escape in the host is kept verbatim, so case is not folded there
    assume("%" not in host)
    assert host == host.lower()
    # only ONE trailing dot is stripped, so a doubly-dotted input keeps the second one
    assert not host.startswith("www.")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://newco.applytojob.com/x", "newco.applytojob.com"),
        ("newco.applytojob.com:443/x", "newco.applytojob.com"),
        ("https://WWW.Newco.ApplyToJob.COM.:443/x", "newco.applytojob.com"),
        ("https://user@example.com/x", "example.com"),
        ("https://other.applytojob.com./apply", "other.applytojob.com"),
    ],
)
def test_seed_host_drops_port_userinfo_www_and_one_root_dot(
    value: str, expected: str
) -> None:
    assert seed_host(value) == expected


@pytest.mark.parametrize("value", ["", "https://", "https://[broken/x", "https://:443/x"])
def test_seed_host_refuses_a_hostless_value(value: str) -> None:
    with pytest.raises(UnroutableSeedURL):
        seed_host(value)


# --------------------------------------------------------------------------
# 5. normalize_url
# --------------------------------------------------------------------------

_TRACKING: tuple[str, ...] = (
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gh_src", "ref", "source", "gclid", "fbclid", "lever_id", "invented_next",
)

_ALLOWLISTED: tuple[str, ...] = (
    "gh_jid", "jid", "id", "jobid", "req_id", "requisitionid", "posting_id", "lever_id",
)


@given(value=_char_injection)
def test_normalize_url_never_raises(value: str) -> None:
    assert isinstance(normalize_url(value), str)


@given(value=_char_injection)
def test_normalize_url_is_idempotent_on_real_shapes(value: str) -> None:
    once = normalize_url(value)
    # Left out: the output carries values decoded, so an encoded `&` or `#`, or trailing whitespace,
    # inside one is read differently the second time. Nothing in the module promises otherwise.
    assume("%26" not in value and "%23" not in value)
    assume(not any(ch in value for ch in _LINE_BREAKS + ("\x0b", "\x0c", "\x1f", " ")))
    assert normalize_url(once) == once


@given(
    params=st.lists(
        st.tuples(
            st.sampled_from(_ALLOWLISTED + _TRACKING),
            st.text(alphabet="abcXYZ019_-", min_size=1, max_size=8),
        ),
        unique_by=lambda pair: pair[0].casefold(),
        min_size=1,
        max_size=8,
    )
)
def test_normalize_url_param_order_tracking_and_allowlist(params: list[tuple[str, str]]) -> None:
    query = "&".join(f"{name}={value}" for name, value in params)
    url = f"https://www.example.com/jobs/acme?{query}&extra=dropme"
    once = normalize_url(url)
    # order does not matter: the same pairs shuffled normalize identically
    shuffled = list(reversed(params))
    shuffled_query = "&".join(f"{name}={value}" for name, value in shuffled)
    assert normalize_url(f"https://example.com/jobs/acme?{shuffled_query}&extra=dropme") == once
    # everything not allowlisted is gone, everything allowlisted survives
    kept = dict(pair.split("=", 1) for pair in once.split("?", 1)[1].split("&")) if "?" in once else {}
    for name, value in params:
        if name.casefold() in _ALLOWLISTED:
            assert kept.get(name) == value or any(
                k.casefold() == name.casefold() and v == value for k, v in kept.items()
            )
        else:
            assert all(k.casefold() != name.casefold() for k in kept)
    assert "extra" not in kept
    assert normalize_url(once) == once


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.example.com/x?ID=1&utm_source=x&jid=2", "https://example.com/x?ID=1&jid=2"),
        ("https://EXAMPLE.com//a//b/?gh_jid=9#frag", "https://example.com/a/b?gh_jid=9"),
        ("https://example.com/x?jid=", "https://example.com/x?jid="),
        ("https://user@example.com/x", "https://example.com/x"),
        ("https://example.com:99999/x?id=1", "https://example.com/x?id=1"),
    ],
)
def test_normalize_url_exact_shapes(url: str, expected: str) -> None:
    assert normalize_url(url) == expected


# --------------------------------------------------------------------------
# parse_posting_target: only the two parser errors ever escape
# --------------------------------------------------------------------------


@given(value=_text_noise)
def test_posting_target_only_raises_the_two_parser_errors(value: str) -> None:
    try:
        result = parse_posting_target(value)
    except (UnknownBoardURL, UnresolvablePostingURL):
        return
    assert isinstance(result, PostingTarget)
    assert result.provider
    assert result.slug
    assert result.posting_ref


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://boards.greenhouse.io/acme/jobs/6000001",
            PostingTarget("greenhouse", "acme", "6000001"),
        ),
        (
            "https://jobs.lever.co/acme/a1000000-0000-0000-0000-000000000001",
            PostingTarget("lever", "acme", "a1000000-0000-0000-0000-000000000001"),
        ),
        (
            "https://jobs.ashbyhq.com/acme/ashby-0001",
            PostingTarget("ashby", "acme", "ashby-0001"),
        ),
        (
            "https://apply.workable.com/acme/j/AAAA111111",
            PostingTarget("workable", "acme", "AAAA111111"),
        ),
        (
            "https://jobs.smartrecruiters.com/acme/12308096-quality-assurance-manager",
            PostingTarget("smartrecruiters", "acme", "12308096"),
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/Remote/Eng_JR1000001",
            PostingTarget(
                "workday",
                "acme.wd5.myworkdayjobs.com/acme/AcmeCareers",
                "JR1000001",
            ),
        ),
        (
            "https://lifeattiktok.com/search/7509598272319719687",
            PostingTarget("tiktok", "tiktok", "7509598272319719687"),
        ),
        (
            "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/344533",
            PostingTarget("oraclehcm", "acme.fa.us2.oraclecloud.com/CX_1", "344533"),
        ),
    ],
)
def test_posting_target_exact_shapes(url: str, expected: PostingTarget) -> None:
    assert parse_posting_target(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io/acme",
        "https://boards.greenhouse.io/acme/jobs/123/apply",
        "https://jobs.lever.co/acme/a100/apply",
        "https://jobs.smartrecruiters.com/acme/99c06c61-284f-4c2b-bd4d-1a7b53bf3fa4",
        "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/EngNoDigit",
        "https://lifeattiktok.com/search",
        "https://lifeattiktok.com/search/abc",
    ],
)
def test_posting_target_refuses_wrong_shapes(url: str) -> None:
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://[broken/x",
        "https://example.com/careers/123",
        "https://jobs.acme.test/global/en/job/100001BR",
    ],
)
def test_posting_target_propagates_unknown_board_url(url: str) -> None:
    with pytest.raises(UnknownBoardURL):
        parse_posting_target(url)


# --------------------------------------------------------------------------
# 6. Helpers that return ... | None
# --------------------------------------------------------------------------

_ADP_CID = "12345678-1234-1234-1234-123456789012"
_ADP_GOOD = (
    "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
    f"?cid={_ADP_CID}&ccId=19000101_000001&jobId=12345"
)
_ADP_EXPECTED = (
    "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/"
    f"job-requisitions/12345?cid={_ADP_CID}&ccId=19000101_000001&lang=en_US&locale=en_US"
)
_SR_GOOD = "https://jobs.smartrecruiters.com/Acme/123456789012-quality-assurance-manager"
_SR_EXPECTED = (
    "https://api.smartrecruiters.com/v1/companies/acme/postings/123456789012",
    "123456789012",
)
_EF_GOOD = "https://acme.eightfold.ai/careers/job/123456"
_EF_EXPECTED = ("acme.eightfold.ai", "123456")
_APPLE_GOOD = "https://jobs.apple.com/en-us/details/200123456789/some-title"
_ORACLE_GOOD = (
    "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1001"
)
_ORACLE_EXPECTED = (
    "https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
    "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=1001,siteNumber=CX_1"
)
_WORKDAY_GOOD = "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/Eng_JR1"
_WORKDAY_EXPECTED = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/job/Remote/Eng_JR1"

_HELPERS: tuple[tuple[str, Callable[[str], object], str, object], ...] = (
    ("adp", adp.requisition_url_for_page, _ADP_GOOD, _ADP_EXPECTED),
    ("smartrecruiters", smartrecruiters.posting_api_target, _SR_GOOD, _SR_EXPECTED),
    ("eightfold", eightfold.position_page_target, _EF_GOOD, _EF_EXPECTED),
    ("apple", apple.detail_position_id, _APPLE_GOOD, "200123456789"),
    ("oraclehcm", oraclehcm.details_url_for_page, _ORACLE_GOOD, _ORACLE_EXPECTED),
    ("workday", workday.cxs_job_url, _WORKDAY_GOOD, _WORKDAY_EXPECTED),
)


@given(data=st.data())
def test_helpers_never_raise_on_noisy_text(data: st.DataObject) -> None:
    helper = data.draw(st.sampled_from(_HELPERS))
    fn = helper[1]
    noisy = data.draw(_text_noise)
    # an unbalanced bracket or a bad port in the authority raises a bare
    # ValueError instead of None; those classes are pinned as xfails below
    assume("[" not in noisy and "]" not in noisy)
    assume(":99999" not in noisy and ":abc" not in noisy)
    result = fn(noisy)
    assert result is None or isinstance(result, (str, tuple))


@pytest.mark.parametrize(("name", "fn", "good", "expected"), _HELPERS)
def test_helpers_return_the_hand_written_value(
    name: str, fn: Callable[[str], object], good: str, expected: object
) -> None:
    assert fn(good) == expected


@pytest.mark.parametrize(
    ("name", "fn", "lookalike"),
    [
        (
            "adp",
            adp.requisition_url_for_page,
            _ADP_GOOD.replace("workforcenow.adp.com", "workforcenow.adp.com.evil.com"),
        ),
        (
            "smartrecruiters",
            smartrecruiters.posting_api_target,
            _SR_GOOD.replace("jobs.smartrecruiters.com", "jobs.smartrecruiters.com.evil.com"),
        ),
        (
            "apple",
            apple.detail_position_id,
            _APPLE_GOOD.replace("jobs.apple.com", "jobs.apple.com.evil.com"),
        ),
        (
            "oraclehcm",
            oraclehcm.details_url_for_page,
            _ORACLE_GOOD.replace("acme.fa.us2.oraclecloud.com", "notoraclecloud.com"),
        ),
        (
            "workday",
            workday.cxs_job_url,
            _WORKDAY_GOOD.replace("acme.wd5.myworkdayjobs.com", "notmyworkdayjobs.com"),
        ),
    ],
)
def test_helpers_return_none_for_a_lookalike_host(
    name: str, fn: Callable[[str], object], lookalike: str
) -> None:
    assert fn(lookalike) is None


# eightfold takes any host by design: the shape alone never proves the host is
# eightfold, and the caller still requires the career page to carry its boot blob.
def test_eightfold_page_target_takes_any_well_formed_host() -> None:
    assert eightfold.position_page_target(_EF_GOOD) == _EF_EXPECTED
    assert eightfold.position_page_target("https://evil.example.com/careers/job/123456") == (
        "evil.example.com",
        "123456",
    )
    assert eightfold.position_page_target("https://localhost/careers/job/123456") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/Eng_JR1/apply",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/job/Remote/Eng_JR1",
        ),
        (
            "https://wd5.myworkdaysite.com/recruiting/acme/AcmeCareers/job/Remote/Eng_JR1",
            "https://wd5.myworkdaysite.com/wday/cxs/acme/AcmeCareers/job/Remote/Eng_JR1",
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/Remote/Eng_JR1",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/job/Remote/Eng_JR1",
        ),
    ],
)
def test_workday_cxs_job_url_shapes(value: str, expected: str) -> None:
    assert workday.cxs_job_url(value) == expected


def test_oracle_site_less_page_asks_without_a_site() -> None:
    assert oraclehcm.details_url_for_page(
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/1001"
    ) == (
        "https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=1001"
    )
    assert oraclehcm.details_url_for_page(
        "https://enterpriseplatform.dell.com/hcmUI/CandidateExperience/en/job/1001"
    ) == (
        "https://enterpriseplatform.dell.com/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=1001"
    )


# --------------------------------------------------------------------------
# Helpers that raise urlsplit's bare ValueError on a bad port or bracket.
# The modules describe their answers as "or None if url is not one"; a bad
# port is not one, so the broad tests above pin each smallest input here.
# --------------------------------------------------------------------------

_BAD_PORT_INPUTS: tuple[tuple[str, Callable[[str], object], str], ...] = (
    (
        "adp",
        adp.requisition_url_for_page,
        _ADP_GOOD.replace("workforcenow.adp.com", "workforcenow.adp.com:99999"),
    ),
    (
        "smartrecruiters",
        smartrecruiters.posting_api_target,
        _SR_GOOD.replace("jobs.smartrecruiters.com", "jobs.smartrecruiters.com:99999"),
    ),
)

_BRACKET_INPUTS: tuple[tuple[str, Callable[[str], object]], ...] = (
    ("adp", adp.requisition_url_for_page),
    ("smartrecruiters", smartrecruiters.posting_api_target),
    ("eightfold", eightfold.position_page_target),
    ("apple", apple.detail_position_id),
    ("oraclehcm", oraclehcm.details_url_for_page),
    ("workday", workday.cxs_job_url),
)


@pytest.mark.parametrize(("name", "fn", "value"), _BAD_PORT_INPUTS)
@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "reading .port raises a bare ValueError for an out-of-range port "
        "instead of the promised None"
    ),
)
def test_helper_returns_none_for_a_bad_port(
    name: str, fn: Callable[[str], object], value: str
) -> None:
    assert fn(value) is None


@pytest.mark.parametrize(("name", "fn"), _BRACKET_INPUTS)
@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="urlsplit raises a bare ValueError on an unbalanced bracket instead of None",
)
def test_helper_returns_none_for_an_unbalanced_bracket(
    name: str, fn: Callable[[str], object]
) -> None:
    assert fn("https://[broken/x") is None


# --------------------------------------------------------------------------
# split_slug in workday, oraclehcm and phenom
# --------------------------------------------------------------------------


@given(value=_text_noise)
def test_split_slug_only_ever_raises_value_error(value: str) -> None:
    for splitter in (workday.split_slug, oraclehcm.split_slug, phenom.split_slug):
        try:
            splitter(value)
        except ValueError:
            continue


@pytest.mark.parametrize(
    ("splitter", "value", "expected"),
    [
        (
            workday.split_slug,
            "acme.wd5.myworkdayjobs.com/acme/AcmeCareers",
            ("acme.wd5.myworkdayjobs.com", "acme", "AcmeCareers"),
        ),
        (
            workday.split_slug,
            "ACME.WD5.MYWORKDAYJOBS.COM/ACME/AcmeCareers",
            ("acme.wd5.myworkdayjobs.com", "acme", "AcmeCareers"),
        ),
        (
            oraclehcm.split_slug,
            "acme.fa.us2.oraclecloud.com/CX_1",
            ("acme.fa.us2.oraclecloud.com", "CX_1"),
        ),
        (
            phenom.split_slug,
            "Jobs.Acme.Test/global/en",
            ("jobs.acme.test", "global", "en"),
        ),
    ],
)
def test_split_slug_exact_values(
    splitter: Callable[[str], tuple[str, ...]], value: str, expected: tuple[str, ...]
) -> None:
    assert splitter(value) == expected


@pytest.mark.parametrize(
    ("splitter", "value"),
    [
        (workday.split_slug, "notmyworkdayjobs.com/acme/AcmeCareers"),
        (workday.split_slug, ".myworkdayjobs.com/acme/AcmeCareers"),
        (workday.split_slug, "acme.wd5.myworkdayjobs.com/acme"),
        (workday.split_slug, "acme.wd5.myworkdayjobs.com/acme/AcmeCareers/extra"),
        (workday.split_slug, "@acme.wd5.myworkdayjobs.com/acme/AcmeCareers"),
        (workday.split_slug, "acme.wd5.myworkdayjobs.com/ac\x00me/AcmeCareers"),
        (oraclehcm.split_slug, "notoraclecloud.com/CX_1"),
        (oraclehcm.split_slug, ".oraclecloud.com/CX_1"),
        (oraclehcm.split_slug, "acme.fa.us2.oraclecloud.com/CX;limit=1"),
        (oraclehcm.split_slug, "acme.fa.us2.oraclecloud.com/CX 1"),
        (phenom.split_slug, "jobs.acme.test/global"),
        (phenom.split_slug, "jobs.acme.test/global/en/extra"),
        (phenom.split_slug, "jobs acme.test/global/en"),
    ],
)
def test_split_slug_refuses_malformed_triples(
    splitter: Callable[[str], tuple[str, ...]], value: str
) -> None:
    with pytest.raises(ValueError):
        splitter(value)
