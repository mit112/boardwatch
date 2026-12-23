"""lanes.dereference: URL -> posting-reference, no network involved anywhere in this file.

Every round-trip test below feeds a PINNED fixture through the provider's own shipped
parser to get a real RawPosting, then feeds that posting's real `.url` back through
`parse_posting_target`. Asserting against a hand-written URL would only prove the URL and
the regex agree with each other by construction; this proves the reverse mapping against
recorded evidence instead.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from boardwatch.core.board_urls import UnknownBoardURL, UnregisteredBoardHost
from boardwatch.lanes.dereference import (
    _POSTING_REF_PATTERNS,
    PostingTarget,
    UnresolvablePostingURL,
    parse_posting_target,
    requisition_key,
)
from boardwatch.providers import ashby, greenhouse, lever, tiktok, workable, workday

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_WORKDAY_REF = _POSTING_REF_PATTERNS["workday"]


def _fixture_json(provider: str, name: str) -> Any:
    return json.loads((FIXTURES / provider / name).read_bytes())


@pytest.mark.parametrize(
    ("host", "slug"), [("lifeattiktok.com", "tiktok"), ("joinbytedance.com", "bytedance")]
)
def test_tiktok_round_trip_lands_on_the_boards_own_posting_key(host: str, slug: str) -> None:
    """The id a board scan lists is the id a lane link converges onto, so a lane row is never
    filed under a key the board cannot list (and close). Each tenant's links land on its own
    board (D-713)."""
    jobs = _fixture_json("tiktok", "normal.json")["data"]["job_post_list"]
    assert jobs
    for job in jobs:
        posting = tiktok.parse_job(job, host=host)
        assert posting.url.startswith(f"https://{host}/search/")
        target = parse_posting_target(posting.url)
        assert target == PostingTarget(
            provider="tiktok", slug=slug, posting_ref=posting.provider_posting_id
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://lifeattiktok.com/search",
        "https://lifeattiktok.com/search/abc",
        "https://lifeattiktok.com/search/123/apply",
        "https://lifeattiktok.com/position/123",
        "https://joinbytedance.com/search/123/apply",
    ],
)
def test_a_tiktok_url_that_is_not_search_id_refuses(url: str) -> None:
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(url)


def test_greenhouse_round_trip() -> None:
    jobs = _fixture_json("greenhouse", "normal.json")["jobs"]
    assert jobs
    for job in jobs:
        posting = greenhouse.parse_job(job)
        target = parse_posting_target(posting.url)
        assert target.provider == "greenhouse"
        assert target.slug == "acme"
        assert target.posting_ref == posting.provider_posting_id


def test_lever_round_trip() -> None:
    raw_postings = _fixture_json("lever", "normal.json")
    assert raw_postings
    for raw in raw_postings:
        posting = lever.parse_posting(raw)
        target = parse_posting_target(posting.url)
        assert target.provider == "lever"
        assert target.slug == "acme"
        assert target.posting_ref == posting.provider_posting_id


def test_ashby_round_trip() -> None:
    jobs = _fixture_json("ashby", "normal.json")["jobs"]
    assert jobs
    for job in jobs:
        posting = ashby.parse_job(job)
        target = parse_posting_target(posting.url)
        assert target.provider == "ashby"
        assert target.slug == "acme"
        assert target.posting_ref == posting.provider_posting_id


def test_workable_round_trip() -> None:
    jobs = _fixture_json("workable", "normal.json")["jobs"]
    assert jobs
    for job in jobs:
        posting = workable.parse_job(job)
        target = parse_posting_target(posting.url)
        assert target.provider == "workable"
        assert target.slug == "acme"
        assert target.posting_ref == posting.provider_posting_id


def test_smartrecruiters_posting_url_resolves_to_the_id_not_the_whole_segment() -> None:
    """The evidence this module said it was waiting for now exists, so the refusal is lifted.

    It asked for "a live probe pinning at least one real `postingUrl`". What it got is stronger:
    **3,041 real SmartRecruiters URLs in the live store, on which the extracted reference equals
    the provider's own stored `provider_posting_id` 3,041 times out of 3,041**, plus 363 more from
    an independent second system. That is the convergence this dereference exists to create --
    a lane URL now mints exactly the identity a board scan already wrote.

    The naive hazard the old test pinned is still pinned, from the other side: the reference is
    the ID, never the whole `{id}-{title-slug}` segment.
    """
    target = parse_posting_target(
        "https://jobs.smartrecruiters.com/acme/12308096-quality-assurance-manager"
    )
    assert target.provider == "smartrecruiters"
    assert target.slug == "acme"
    assert target.posting_ref == "12308096"

    # The provider's own constructed-fallback shape -- a bare id -- resolves identically.
    bare = parse_posting_target("https://jobs.smartrecruiters.com/acme/744000122286883")
    assert bare.posting_ref == "744000122286883"


def test_a_smartrecruiters_uuid_reference_still_refuses() -> None:
    """The counter-example that makes the ANCHOR load-bearing rather than decorative.

    SmartRecruiters also issues UUID references -- measured in a second system's ledger:
    `jobs.smartrecruiters.com/servicenow/99c06c61-284f-4c2b-bd4d-1a7b53bf3fa4`. The rule this
    module previously recorded as its candidate future fix was a bare `^\\d+`, and against that
    URL it reads **"99"**: a two-character reference that would collide on
    `UNIQUE(company_id, provider_posting_id)` and overwrite a real body with a revision -- the
    exact defect class SmartRecruiters was refused for originally. Requiring the digit run to END
    the id refuses instead, and out-of-catalog stays a failure rather than a guess.
    """
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(
            "https://jobs.smartrecruiters.com/servicenow/99c06c61-284f-4c2b-bd4d-1a7b53bf3fa4"
        )


def test_workday_round_trip() -> None:
    """The refusal is lifted for IDENTITY, and this pins the round trip the same way the
    four body-inlined providers are pinned: the fixture's own `externalUrl` back through
    `parse_posting_target`, asserted against the `provider_posting_id` the provider itself
    derived. The fixture carries the `en-US` locale form, which is one of the three real
    shapes and the reason the rule is positional rather than a fixed segment run.

    Synthetic-fixture caveat, same as the other four: this proves the mapping is internally
    consistent. The evidence that it holds against REAL URLs is measured elsewhere -- 93,044
    provider-supplied `externalUrl`s in the live store matching the stored
    `provider_posting_id` 93,044 of 93,044, plus an independent 4,407 from job-apps' ledger
    across 606 hosts. See the module docstring.
    """
    listed = _fixture_json("workday", "list_normal.json")["jobPostings"][0]
    detail = _fixture_json("workday", "detail_normal.json")
    posting = workday.parse_posting(
        "acme.wd5.myworkdayjobs.com", "AcmeCareers", listed, detail
    )
    target = parse_posting_target(posting.url)
    assert target.provider == "workday"
    assert target.slug == "acme.wd5.myworkdayjobs.com/acme/AcmeCareers"
    assert target.posting_ref == posting.provider_posting_id
    # Pinned as a LITERAL as well: asserting only against the provider's own output would
    # pass just as happily if both sides drifted to the whole externalPath together.
    assert target.posting_ref == "JR1000001-1"


def test_a_workday_site_named_jobs_now_resolves_instead_of_reading_the_location() -> None:
    """This test USED to assert a refusal, and the change is the point.

    `_CHROME_SEGMENTS` contains `jobs`, and `slug_from_path` skipped anything in it — so Red
    Hat, whose career site is literally named `Jobs`, had its site skipped and the job's CITY
    read as the site. The guard below refused those URLs, which was right as far as it went:
    better to refuse than converge onto a company row for a board that does not exist.

    `slug_from_path` is read by grammar now, so the site is derived CORRECTLY and the URL
    resolves. Refusing 157 live URLs was a mitigation; resolving them is the fix.
    """
    target = parse_posting_target(
        "https://redhat.wd5.myworkdayjobs.com/Jobs/job/Canberra/Senior-Consultant_R-040324-1"
    )
    assert target.slug == "redhat.wd5.myworkdayjobs.com/redhat/Jobs"
    assert target.posting_ref == "R-040324-1"


def test_a_derived_site_that_is_not_the_segment_before_job_still_refuses() -> None:
    """The site guard, which survives the `slug_from_path` fix and is NOT dead code.

    Its live case moved upstream — Red Hat resolves now — so what remains is contrived, and it
    is pinned precisely because it is the only thing left that reaches it: `slug_from_path`
    skips at most ONE leading locale, so a path carrying TWO derives the second locale as the
    career site while the real one sits before `job`. Without the guard that mints a company
    row named `fr-CA` and files a real requisition against it.

    Checked rather than assumed: the prefix rule runs first and swallows every other shape that
    used to reach here, so had this case not existed the guard would have been unreachable and
    should have been deleted rather than kept for comfort.
    """
    with pytest.raises(UnresolvablePostingURL, match="is not the segment before"):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/en-US/fr-CA/AcmeCareers/job/Austin/Eng_REQ999"
        )


def test_a_workday_reference_with_no_digit_bearing_token_refuses() -> None:
    """A board ROOT, or a site slug that merely contains an underscore, is not a posting.

    Measured in the independent ledger: `modernatx.wd1.myworkdayjobs.com/M_tx` would read
    `tx` as a reference -- two characters, shared by every posting at that employer, and a
    collision on `UNIQUE(company_id, provider_posting_id)` that overwrites a real body. The
    digit requirement is what refuses it. This is the Workday analogue of the SmartRecruiters
    UUID case above.
    """
    # This URL REACHES the workday branch and its last segment DOES carry an underscore, so
    # the only thing refusing it is the digit requirement. The earlier version of this test
    # used `M_tx` (refused for having no `job` segment) and `.../Engineer` (refused for having
    # no underscore) -- both would have passed against the unsafe digitless `_([^_]+)$`.
    with pytest.raises(UnresolvablePostingURL, match="not readable"):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote/Engineer_Staff"
        )
    # And the board-root form, which must refuse before the pattern is ever consulted.
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target("https://modernatx.wd1.myworkdayjobs.com/M_tx")


def test_the_workday_reference_pattern_matches_the_providers_own_id_rule() -> None:
    """Convergence is `UNIQUE(company_id, provider_posting_id)`, and `workday._posting_id`
    writes the stored side while this module writes the lane side. They are two separate
    implementations on purpose -- importing the provider would pull `core/politeness` into a
    module that promises no network code -- so the equivalence has to be PINNED or they drift
    apart silently and every Workday lane find stops converging.

    The segments below are the real shapes measured across both populations: a `JR`/`R`/`REQ`
    requisition, a `-1` revision suffix, an underscore inside the requisition itself, and the
    two that must refuse.
    """
    for segment in (
        "Senior-Platform-Engineer_JR1000001-1",
        "Software-Development-Engineer_R170921",
        "Commercial-Counsel_REQ_100000229-1",
        "Actuarial-Analyst-I_R7943",
        "Cyber-Security-Systems-Engineer_REQ_0000077635-2",
    ):
        matched = _WORKDAY_REF.search(segment)
        assert matched is not None, segment
        assert matched.group(1) == workday._posting_id(segment), segment

    for refuses in ("M_tx", "External_Career", "CMU", "apply", "application"):
        assert _WORKDAY_REF.search(refuses) is None, refuses
        # the provider's rule agrees: no digit-bearing token, so it falls back to the whole
        # string, which is exactly the class this module must refuse rather than adopt.
        assert workday._posting_id(refuses) == refuses, refuses


def test_a_workday_path_longer_than_the_measured_shape_refuses() -> None:
    """The segment bound, pinned separately because the reference pattern cannot stand in
    for it. An unbounded tail is the trailing-chrome defect this module refuses lever,
    ashby and workable for: a constant final segment read as a reference collides on
    `UNIQUE(company_id, provider_posting_id)` and overwrites a real body.

    The pattern alone does NOT catch this. Here the extra segment sits BEFORE the
    reference, so the last segment still matches and the URL resolves unless the distance
    from `job` to the end is bounded. Measured over 97,451 real URLs, that distance is
    always 1 or 2; anything else is a shape this repo has not seen and must refuse.
    """
    with pytest.raises(UnresolvablePostingURL, match="is not that shape"):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote-USA/Extra"
            "/Senior-Platform-Engineer_JR1000001-1"
        )
    # And the trailing-chrome direction, for completeness.
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Remote-USA"
            "/Senior-Platform-Engineer_JR1000001-1/apply"
        )


def test_a_second_reference_looking_segment_makes_the_workday_url_ambiguous() -> None:
    """Two segments after `job` is `{location}/{ref}` in every measured URL -- but the shape
    alone cannot tell that from `{ref}/{trailing_chrome}`, and reading the last segment of
    `.../job/Engineer_REQ999/apply_REQ123` yields REQ123 while the posting is REQ999. Ingesting
    that overwrites a real REQ123 as a revision, which is the defect class this module exists
    to prevent and the reason lever, ashby and workable refuse a trailing chrome segment.

    The length bound does NOT catch this: two post-`job` segments is a legal shape. Only
    requiring the reference to be unambiguous does.

    Measured cost: 2 of 91,871 real URLs, both Lowe's, whose location segment ends in a
    digit-bearing token. Given up deliberately -- identity minting fails safe.
    """
    with pytest.raises(UnresolvablePostingURL, match="ambiguous"):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Engineer_REQ999/apply_REQ123"
        )


def test_an_unmeasured_segment_before_the_workday_career_site_refuses() -> None:
    """The prefix is closed, not only the suffix. `slug_from_path` skips ANY number of chrome
    or locale-shaped segments, so without this rule `login/12-34/AcmeCareers/job/...` resolves
    as though it were a canonical URL -- which would contradict the closed-catalog invariant
    this module states about itself.

    The two forms that DO occur are admitted, and pinned here so the rule is not tightened
    into a regression: a locale, and a repeat of the career site itself (measured:
    `SemtechCareers/SemtechCareers`, `en-US/wellsfargojobs/wellsfargojobs`).
    """
    with pytest.raises(UnresolvablePostingURL, match="only a locale or a repeated career site"):
        parse_posting_target(
            "https://acme.wd5.myworkdayjobs.com/login/12-34/AcmeCareers/job/Austin/Eng_REQ999"
        )

    repeated = parse_posting_target(
        "https://semtech.wd1.myworkdayjobs.com/SemtechCareers/SemtechCareers"
        "/job/CAN---Richmond-BC/Product-Manager_REQ3"
    )
    assert repeated.slug == "semtech.wd1.myworkdayjobs.com/semtech/SemtechCareers"
    assert repeated.posting_ref == "REQ3"

    localed = parse_posting_target(
        "https://wf.wd1.myworkdayjobs.com/en-US/wellsfargojobs/wellsfargojobs"
        "/job/ALBUQUERQUE-NM/Business-Banker_R-568"
    )
    assert localed.slug == "wf.wd1.myworkdayjobs.com/wf/wellsfargojobs"
    assert localed.posting_ref == "R-568"


def test_a_workday_url_on_the_myworkdaysite_host_still_raises_unknown_board_url() -> None:
    """Not an oversight, and adding the host suffix would NOT fix it. The same tenant is
    stored under the other host -- `chewy.wd5.myworkdayjobs.com/chewy/External` -- so a slug
    parsed out of `wd5.myworkdaysite.com/recruiting/chewy/External/...` would still not equal
    it, and would mint a second company row rather than converge. 5,472 live-store URLs.
    """
    with pytest.raises(UnknownBoardURL):
        parse_posting_target(
            "https://wd5.myworkdaysite.com/recruiting/chewy/External/job/Plantation-FL/Vet_8271"
        )


def test_bare_board_root_refuses() -> None:
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target("https://boards.greenhouse.io/acme")


@pytest.mark.parametrize(
    "board_root",
    ["boards.greenhouse.io/acme", "jobs.lever.co/acme", "apply.workable.com/acme"],
)
def test_a_scheme_less_board_root_refuses_too(board_root: str) -> None:
    """parse_board_target accepts scheme-less input by prefixing `https://`, so these ARE
    recognized board targets. _path_segments must normalize the same way — otherwise
    urlparse reads the hostname as the first path segment and the board root parses as a
    posting whose reference is the slug. The scheme-ful test above cannot catch that."""
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(board_root)


@pytest.mark.parametrize(
    "chrome_url",
    [
        # Each is the sibling field of the canonical URL in that provider's own pinned
        # fixture: lever `applyUrl`, ashby `applyUrl`, workable `application_url`.
        "https://jobs.lever.co/acme/a1000000-0000-4000-8000-000000000001/apply",
        "https://jobs.ashbyhq.com/acme/ashby-0001/application",
        "https://apply.workable.com/acme/j/AAAA111111/apply",
        "https://apply.workable.com/acme/j/AAAA111111/apply/",
        "https://boards.greenhouse.io/acme/jobs/6000001/apply",
    ],
)
def test_a_trailing_chrome_segment_refuses_rather_than_becoming_the_posting_ref(
    chrome_url: str,
) -> None:
    """`/apply` and `/application` are the providers' canonical APPLICATION URLs, and
    aggregators deep-link to them. Read as a posting reference they are CONSTANT per
    provider, so two postings at one employer would collide on
    UNIQUE(company_id, provider_posting_id) — the second applied as a revision of the
    first, one real body overwritten, and closed after two misses because no `complete`
    board scan ever lists `apply`."""
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target(chrome_url)


def test_a_path_shorter_than_its_providers_shape_refuses() -> None:
    """Greenhouse is `{slug}/jobs/{id}`, so a two-segment path is not a posting URL even
    though it is not a bare board root either. The rule is an exact shape, not a minimum
    length — `boards.greenhouse.io/embed/job_app` would otherwise yield `job_app`."""
    with pytest.raises(UnresolvablePostingURL):
        parse_posting_target("https://boards.greenhouse.io/embed/job_app")


def test_unrecognized_url_raises_unknown_board_url_not_unresolvable() -> None:
    # Not a recognized board target at all: board_urls' own error must propagate
    # unchanged, distinct from our UnresolvablePostingURL.
    with pytest.raises(UnknownBoardURL):
        parse_posting_target("https://example.com/careers/123")


def test_posting_target_is_frozen() -> None:
    target = PostingTarget(provider="greenhouse", slug="acme", posting_ref="1")
    with pytest.raises(AttributeError):
        target.slug = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "jibe_posting_url",
    [
        # The three on-site posting paths measured live on 2026-09-06, on the synthetic host.
        "https://careers.acme.test/jobs/1000001",
        "https://careers.acme.test/careers-home/jobs/1000001",
        "https://careers.acme.test/main/jobs/1000001",
    ],
)
def test_a_jibe_posting_url_is_not_dereferenceable(jibe_posting_url: str) -> None:
    """jibe is absent from `_POSTING_PATH_SHAPES` BY DECISION (see the module docstring), and
    it never reaches that catalog: a Jibe board lives on the employer's own hostname, so the
    provider registers no paste host and no suffix and `parse_board_target` refuses first.

    `UnregisteredBoardHost` is the RIGHT class here and the assertion pins it: it means "no
    provider registers this host", which is exactly true, and it subclasses `UnknownBoardURL`
    so every existing `except UnknownBoardURL` in the lanes keeps catching it unchanged. What
    must never happen is a `PostingTarget` — the posting path varies per tenant, so reading a
    reference out of one would be the guess this module exists to refuse."""
    assert issubclass(UnregisteredBoardHost, UnknownBoardURL)
    with pytest.raises(UnregisteredBoardHost):
        parse_posting_target(jibe_posting_url)


def test_jibe_is_in_neither_dereference_catalog() -> None:
    """Pinned by NAME so a later edit that quietly adds a shape row has to face this test and
    the docstring section it contradicts."""
    from boardwatch.lanes.dereference import _POSTING_PATH_SHAPES

    assert "jibe" not in _POSTING_PATH_SHAPES
    assert "jibe" not in _POSTING_REF_PATTERNS


def test_a_phenom_posting_url_is_not_a_recognized_board_target_at_all() -> None:
    """Phenom career sites run on the EMPLOYER's own domain, so the provider registers neither
    a paste host nor a host suffix and `parse_board_target` refuses first. The distinction
    matters to a lane deciding what to file as a tier-D seed: this is UnregisteredBoardHost
    ("no provider claims this host"), NOT UnresolvablePostingURL ("recognized, but no reference
    is evidenced"). A `_POSTING_PATH_SHAPES` row would be a guess — the posting path varies per
    site and `applyUrl` points at the underlying ATS on two of the three measured sites."""
    assert issubclass(UnregisteredBoardHost, UnknownBoardURL)
    with pytest.raises(UnregisteredBoardHost):
        parse_posting_target("https://jobs.acme.test/global/en/job/100001BR")


def test_phenom_is_in_neither_dereference_catalog() -> None:
    """Pinned by NAME, the same way jibe is: a later edit that quietly adds a shape row has to
    face this test and the docstring section it contradicts."""
    from boardwatch.lanes.dereference import _POSTING_PATH_SHAPES

    assert "phenom" not in _POSTING_PATH_SHAPES
    assert "phenom" not in _POSTING_REF_PATTERNS


@pytest.mark.parametrize(
    "amazon_url",
    [
        # The posting shape measured on 2,597 of 2,597 rows of a full live category, and the
        # search URL a user is most likely to paste. Neither path names a category.
        "https://www.amazon.jobs/en/jobs/10530555/senior-platform-engineer",
        "https://amazon.jobs/en/jobs/10530555/senior-platform-engineer",
        "https://www.amazon.jobs/en/search?category%5B%5D=Software+Development",
        "https://www.amazon.jobs/",
    ],
)
def test_an_amazon_url_is_not_dereferenceable_and_is_not_a_tier_d_seed(amazon_url: str) -> None:
    """amazon is the only refusal in this module that fails on the SLUG, not the path.

    The posting REFERENCE is perfectly recoverable -- `/en/jobs/{id_icims}/{title-slug}` held on
    2,597 of 2,597 rows. The BOARD is not: an amazon board is one job CATEGORY and the category
    is a query parameter, so no path segment names one, and a `PostingTarget`'s slug is what
    names the company row a hit converges onto. Guessing it would mint a duplicate Amazon row
    per aggregator hit and converge nothing.

    The CLASS is the assertion that matters. It must be the BASE `UnknownBoardURL` and NOT
    `UnregisteredBoardHost`: amazon.jobs IS a registered host, so the indeed and JSON-LD lanes
    must not file it as a tier-D vendor seed. (jibe and phenom take the subclass, correctly,
    because no provider registers their hosts at all.)"""
    with pytest.raises(UnknownBoardURL) as raised:
        parse_posting_target(amazon_url)
    assert not isinstance(raised.value, UnregisteredBoardHost)
    assert not isinstance(raised.value, UnresolvablePostingURL)


def test_the_amazon_refusal_carries_the_qualified_form_a_user_can_type() -> None:
    """A dead end with no way out is a worse diagnostic than none. The provider's `slug_help`
    is what turns this refusal into an instruction, and it reaches the user only because
    `slug_from_path` returns None -- the default first-segment extractor would hand
    `normalize_slug` the locale segment `en` and produce a catalog complaint about a word the
    user never typed."""
    with pytest.raises(UnknownBoardURL, match="amazon:software-development"):
        parse_posting_target("https://www.amazon.jobs/en/jobs/10530555/senior-platform-engineer")


def test_amazon_is_in_neither_dereference_catalog() -> None:
    """Pinned by NAME, the same way jibe and phenom are. It matters more here than for those
    two: amazon's path IS uniform, so a shape row looks reasonable right up to the point where
    it invents a category."""
    from boardwatch.lanes.dereference import _POSTING_PATH_SHAPES

    assert "amazon" not in _POSTING_PATH_SHAPES
    assert "amazon" not in _POSTING_REF_PATTERNS


@pytest.mark.parametrize(
    "apple_url",
    [
        # The one posting shape, verified live 2026-09-07, and the search URL a user is most
        # likely to paste. Neither path names a country.
        "https://jobs.apple.com/en-us/details/200313970/systems-power-integrity-engineer",
        "https://jobs.apple.com/en-us/search?location=united-states-USA&page=1",
        "https://jobs.apple.com/en-us/search",
        "https://jobs.apple.com/",
    ],
)
def test_an_apple_url_is_not_dereferenceable_and_is_not_a_tier_d_seed(apple_url: str) -> None:
    """apple joins amazon as a refusal that fails on the SLUG rather than the path, and it is
    the sharper case of the two.

    The posting REFERENCE is not merely recoverable, it is trivial: `/{locale}/details/{id}/
    {title}` is ONE fixed shape whose id segment is exactly what `providers/apple.py` stores as
    `provider_posting_id`. The BOARD is what cannot be filled -- an apple board is one COUNTRY
    and the country is a query parameter, so no path segment names one, and the locale segment
    (`en-us`) is served for every country and is not a board.

    Guessing the largest board would be wrong for about a quarter of the corpus (measured
    2026-09-07: 4,509 of 6,108 position-location rows were United States), and a multi-location
    requisition belongs to several country boards at once -- one measured posting listed four
    locations -- so there is no single correct slug even in principle.

    The CLASS is the assertion that matters, for the same reason it is in amazon's test: the
    base `UnknownBoardURL` and NOT `UnregisteredBoardHost`, because jobs.apple.com IS a
    registered host and the indeed and JSON-LD lanes must not file it as a tier-D vendor seed."""
    with pytest.raises(UnknownBoardURL) as raised:
        parse_posting_target(apple_url)
    assert not isinstance(raised.value, UnregisteredBoardHost)
    assert not isinstance(raised.value, UnresolvablePostingURL)


def test_the_apple_refusal_carries_the_qualified_form_a_user_can_type() -> None:
    """The provider's `slug_help` turns the refusal into an instruction, and it reaches the user
    only because `slug_from_path` returns None -- the default first-segment extractor would hand
    `normalize_slug` the locale segment `en-us` and complain about a catalog token nobody
    typed."""
    with pytest.raises(UnknownBoardURL, match="apple:united-states"):
        parse_posting_target(
            "https://jobs.apple.com/en-us/details/200313970/systems-power-integrity-engineer"
        )


def test_apple_is_in_neither_dereference_catalog() -> None:
    """Pinned by NAME. It matters here for amazon's reason and one more: apple's path is not
    just uniform but SHORTER than the grammar's `{slug}/{*fixed}/{ref}`, so a shape row would
    read the locale as the board and resolve confidently to the wrong company row."""
    from boardwatch.lanes.dereference import _POSTING_PATH_SHAPES

    assert "apple" not in _POSTING_PATH_SHAPES
    assert "apple" not in _POSTING_REF_PATTERNS


_WD_COUNTED = "https://acme.wd1.myworkdayjobs.com/{site}/job/Austin/Engineer_{ref}"


@pytest.mark.parametrize(
    ("site", "ref"), [("External", "JR104456-1"), ("External", "JR104456-4"), ("Campus", "JR104456-4")]
)
def test_a_workday_counter_is_the_same_requisition(site: str, ref: str) -> None:
    plain = requisition_key(_WD_COUNTED.format(site="External", ref="JR104456"))
    assert plain is not None
    assert requisition_key(_WD_COUNTED.format(site=site, ref=ref)) == plain


def test_a_two_digit_workday_counter_is_dropped() -> None:
    assert requisition_key(_WD_COUNTED.format(site="External", ref="JR104456-12")) == (
        requisition_key(_WD_COUNTED.format(site="External", ref="JR104456"))
    )


@pytest.mark.parametrize("ref", ["24-12", "R-083858", "JR104456-123", "REQ2026-01"])
def test_a_workday_ending_that_is_no_counter_is_kept(ref: str) -> None:
    key = requisition_key(_WD_COUNTED.format(site="External", ref=ref))
    assert key is not None
    assert key[2] == ref.lower()


def test_another_providers_reference_ending_in_a_counter_is_kept() -> None:
    url = "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/{ref}"
    counted = requisition_key(url.format(ref="341917-1"))
    assert counted is not None
    assert counted[2] == "341917-1"
    assert counted != requisition_key(url.format(ref="341917"))
