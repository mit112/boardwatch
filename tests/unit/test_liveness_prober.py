"""The PRODUCTION probe, driven through the real `Fetcher` (P6 item 6).

Every other liveness test injects a fake prober, which is right for the pipeline seam and blind
to the thing most likely to break: `Fetcher._send_once` raises `FetchFailure` for every non-200,
so the gone-status arrives as an exception attribute rather than a return value. If
`status_code` ever stops arriving as an `int` — a refactor, a wrapper, a provider-side change —
`status_code in GONE_STATUSES` is silently False forever and the probe finds nothing with the
whole suite green. That is this repo's silent-None class, and these tests exist for it.

respx + a real `Fetcher` is the repo's standard network seam (see `tests/contract/`).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import httpx
import pytest
import respx
from linkedin_shape import job_posting_html, search_cards, top_card_html

from boardwatch.core import politeness
from boardwatch.core.html_text import html_to_text
from boardwatch.core.liveness import Liveness
from boardwatch.core.settings import Settings
from boardwatch.pipeline.liveness import (
    BoardStatusLookup,
    ask_side_by_side,
    build_prober,
    check_leads,
)

URL = "https://boards.example.test/j/42"


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every pause the client takes, recorded and not taken."""
    slept: list[float] = []
    monkeypatch.setattr(politeness.time, "sleep", slept.append)
    return slept


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        data_dir=tmp_path, config_dir=tmp_path, per_host_delay_seconds=0.25, **overrides
    )


@respx.mock
def test_a_404_from_the_real_fetcher_is_read_as_GONE(tmp_path: Path) -> None:  # noqa: N802
    """The path production actually takes. A 404 never reaches `verdict_for_status` — the
    Fetcher raises first — so this is the only test that proves the probe can find anything."""
    route = respx.get(URL).mock(return_value=httpx.Response(404))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "dead"
    assert result.signal == "refetch_gone"
    assert route.called


@respx.mock
def test_a_410_from_the_real_fetcher_is_read_as_GONE(tmp_path: Path) -> None:  # noqa: N802
    respx.get(URL).mock(return_value=httpx.Response(410))

    assert build_prober(_settings(tmp_path))(42, URL).verdict == "dead"


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
def test_a_gone_status_reached_through_a_redirect_is_DEAD_for_an_ordinary_page(  # noqa: N802
    tmp_path: Path, status: int
) -> None:
    """D-800: the user who follows the stored link ends at the 404, and all 15 of 15 measured were
    dead in a browser. Two strikes in different runs are still needed to close the posting. A
    provider's API answered from elsewhere stays `unknown` (the Workday, Oracle and LinkedIn
    tests below).

    Only the real client can prove this: the fake probers elsewhere never redirect."""
    respx.get(URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://new.example/careers"})
    )
    moved = respx.get("https://new.example/careers").mock(return_value=httpx.Response(status))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert moved.called  # the chain really was followed, or this test proves nothing
    assert result.verdict == "dead"
    assert result.signal == "page_gone_after_redirect"


@respx.mock
def test_a_404_on_the_URL_ITSELF_still_withholds_after_the_redirect_rule(  # noqa: N802
    tmp_path: Path,
) -> None:
    """The other half of the pair, and the one that keeps the gate alive: forgiving redirected
    gone-statuses must not quietly forgive direct ones. `response.history` is empty here."""
    respx.get(URL).mock(return_value=httpx.Response(404))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "dead"
    assert result.signal == "refetch_gone"


@respx.mock
def test_a_200_is_alive(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=b"still hiring"))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "alive"
    assert result.signal == "refetch_ok"


@respx.mock
def test_a_403_is_UNKNOWN_and_is_served(tmp_path: Path) -> None:  # noqa: N802
    """Measured 2026-08-10: a live Pinterest posting answers 403 to an unfamiliar user agent."""
    respx.get(URL).mock(return_value=httpx.Response(403))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "unknown"
    assert result.withholds is False


@respx.mock
def test_a_transport_error_is_UNKNOWN_and_is_served(tmp_path: Path) -> None:  # noqa: N802
    respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "unknown"
    assert result.withholds is False
    assert "refused" in result.detail  # the reason survives, so a run can be diagnosed


@pytest.mark.parametrize(
    "url",
    [
        "https://jobs.smartrecruiters.com:99999/Acme/744000012345678-engineer",
        "https://workforcenow.adp.com:99999/mascsr/default/mdf/recruitment/recruitment.html",
        "https://[broken/j/42",
    ],
)
def test_a_stored_URL_that_cannot_be_asked_never_stops_the_sweep(  # noqa: N802
    tmp_path: Path, url: str
) -> None:
    result = build_prober(_settings(tmp_path))(42, url)

    assert result.verdict == "unknown"
    assert result.withholds is False


@respx.mock
def test_an_answer_nested_past_the_json_parser_is_UNKNOWN(tmp_path: Path) -> None:  # noqa: N802
    """`json.loads` raises RecursionError there, not ValueError, and the body is read outside
    the probe's own `try`: unhandled, one answer would stop the whole sweep."""
    page = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Engineer_JR1"
    respx.get(url__startswith="https://acme.wd5.myworkdayjobs.com/wday/cxs/").mock(
        return_value=httpx.Response(200, content=b"[" * 1_000_000)
    )

    assert build_prober(_settings(tmp_path))(42, page).verdict == "unknown"


@respx.mock
def test_the_probe_requests_the_URL_it_was_GIVEN(tmp_path: Path) -> None:  # noqa: N802
    """The fake prober in the pipeline suite ignores its `url` argument, so nothing else pins
    the probe's only real input. Rewriting or truncating the URL would pass every other test."""
    route = respx.get(URL).mock(return_value=httpx.Response(200))

    build_prober(_settings(tmp_path))(42, URL)

    assert str(route.calls[0].request.url) == URL


@respx.mock
def test_the_probe_does_NOT_retry(tmp_path: Path) -> None:  # noqa: N802
    """`retry_attempts=1` is the docstring's whole latency argument, and 503 is in the Fetcher's
    retryable set — so with the default of 3 this route would be called three times and a
    shortlist of 20 against a sick host would cost the operator their morning."""
    route = respx.get(URL).mock(return_value=httpx.Response(503))

    result = build_prober(_settings(tmp_path, retry_attempts=3))(42, URL)

    assert route.call_count == 1
    assert result.verdict == "unknown"


@respx.mock
def test_a_500_never_withholds_however_the_client_reports_it(tmp_path: Path) -> None:
    """A server having a bad minute says nothing about the requisition."""
    respx.get(URL).mock(return_value=httpx.Response(500))

    assert build_prober(_settings(tmp_path))(42, URL).withholds is False


def test_the_probe_survives_a_client_that_raises_something_unforeseen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broad `except Exception` is deliberate: nothing except an explicit gone-status may
    withhold a lead, so an unforeseen client fault must not become a silent veto."""
    import boardwatch.pipeline.liveness as module  # noqa: PLC0415

    class Boom:
        def get(self, url: str, validators: object = None) -> object:
            raise RuntimeError("something nobody predicted")

    monkeypatch.setattr(module, "Fetcher", lambda settings: Boom())

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "unknown"
    assert result.withholds is False
    assert "RuntimeError" in result.detail


# --- Workday: the CXS endpoint, never the page ---------------------------------------------
#
# Every closed Workday requisition measured answered HTTP 200 on its PAGE (0 of 37, D-325), so a
# page probe can only ever say `alive`. The expected shapes below are the ones measured on the
# CXS endpoint 2026-10-25/27 (23 known-closed, 9 known-open, 9 more S22 closures), not values
# read back from the classifier.

WD_PAGE = "https://acme.wd5.myworkdayjobs.com/en-US/Acme_Careers/job/Austin-TX/Engineer_R123?src=li"
WD_CXS = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Acme_Careers/job/Austin-TX/Engineer_R123"
# The body measured live 2026-10-27, error-case id aside.
S22_BODY = b'{"errorCode":"S22","errorCaseId":"X","httpStatus":403,"message":"permission denied"}'


@pytest.mark.parametrize(
    ("page", "cxs"),
    [
        (WD_PAGE, WD_CXS),
        (
            "https://acme.wd1.myworkdayjobs.com/Acme_Careers/job/Remote/Engineer_JR42",
            "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Acme_Careers/job/Remote/Engineer_JR42",
        ),
        (
            "https://wd1.myworkdaysite.com/en-US/recruiting/uchicago/External/job/Chicago-IL/Analyst_JR1",
            "https://wd1.myworkdaysite.com/wday/cxs/uchicago/External/job/Chicago-IL/Analyst_JR1",
        ),
        # A 2-letter locale, peeled only because what remains is the exact posting shape.
        (
            "https://acme.wd5.myworkdayjobs.com/es/Acme_Careers/job/Madrid/Ingeniero_R7",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Acme_Careers/job/Madrid/Ingeniero_R7",
        ),
        # ...and a 2-letter SITE is still a site: peeling it would leave three segments.
        (
            "https://acme.wd5.myworkdayjobs.com/US/job/Austin-TX/Engineer_R8",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/US/job/Austin-TX/Engineer_R8",
        ),
        # T282: an `/apply` tail is dropped; the endpoint answers it as dead for an open posting.
        (
            "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Austin-TX/Engineer_R123/apply",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Acme_Careers/job/Austin-TX/Engineer_R123",
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme_Careers/job/Austin-TX/Engineer_R123/APPLY",
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Acme_Careers/job/Austin-TX/Engineer_R123",
        ),
    ],
)
def test_a_workday_page_maps_to_its_cxs_endpoint(page: str, cxs: str) -> None:
    from boardwatch.providers.workday import cxs_job_url  # noqa: PLC0415

    assert cxs_job_url(page) == cxs


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers",  # a board, not a posting
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers/details/Engineer_R123",
        # No location segment. A real shape, but a URL cut off after its location has it too,
        # and the endpoint answers a location asked as a ref 404 (D-728).
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Engineer_R123",
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Austin_TX-3525",
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Engineer_R123/apply",
        "https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Austin-TX/Engineer_R123/apply/x",
        "https://wd1.myworkdaysite.com/recruiting/uchicago/External",
        "https://wd1.myworkdaysite.com/recruiting/uchicago/es/External/job/Madrid/Analyst_JR1",
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://notmyworkdayjobs.com/Acme/job/X/Y_R1",
    ],
)
def test_anything_else_keeps_the_page_probe(url: str) -> None:
    from boardwatch.providers.workday import cxs_job_url  # noqa: PLC0415

    assert cxs_job_url(url) is None


@respx.mock
def test_a_workday_page_is_never_fetched_its_cxs_endpoint_is(tmp_path: Path) -> None:
    page = respx.get(WD_PAGE).mock(return_value=httpx.Response(200))
    cxs = respx.get(WD_CXS).mock(return_value=httpx.Response(403, content=S22_BODY))

    build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert not page.called
    assert cxs.call_count == 1
    assert cxs.calls[0].request.headers["accept"] == "application/json"


@respx.mock
def test_a_cxs_403_naming_S22_is_DEAD(tmp_path: Path) -> None:  # noqa: N802
    respx.get(WD_CXS).mock(return_value=httpx.Response(403, content=S22_BODY))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert result.verdict == "dead"
    assert result.signal == "workday_unposted"


@pytest.mark.parametrize(
    "body",
    [
        b"<html>Access denied</html>",
        b"<html>Blocked. Reference S22-4471</html>",  # the code as text, not as the error field
        b'{"errorCode":"S21","message":"S22"}',
    ],
)
@respx.mock
def test_a_cxs_403_WITHOUT_the_S22_error_code_is_unknown(  # noqa: N802
    tmp_path: Path, body: bytes
) -> None:
    """A bot-blocker answers 403 too. The body code is the evidence, not the status."""
    respx.get(WD_CXS).mock(return_value=httpx.Response(403, content=body))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert result.verdict == "unknown"
    assert result.withholds is False


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
def test_a_cxs_404_or_410_is_DEAD(tmp_path: Path, status: int) -> None:  # noqa: N802
    respx.get(WD_CXS).mock(return_value=httpx.Response(status))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert result.verdict == "dead"
    assert result.signal == "refetch_gone"


@respx.mock
def test_a_cxs_S22_reached_through_a_redirect_is_served(tmp_path: Path) -> None:  # noqa: N802
    respx.get(WD_CXS).mock(
        return_value=httpx.Response(302, headers={"Location": "https://other.example/x"})
    )
    moved = respx.get("https://other.example/x").mock(
        return_value=httpx.Response(403, content=S22_BODY)
    )

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert moved.called
    assert result.verdict == "unknown"
    assert result.signal == "refetch_gone_after_redirect"


@respx.mock
def test_a_cxs_200_with_a_posting_is_ALIVE(tmp_path: Path) -> None:  # noqa: N802
    body = json.dumps({"jobPostingInfo": {"title": "Engineer", "canApply": True}})
    respx.get(WD_CXS).mock(return_value=httpx.Response(200, content=body.encode()))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert result.verdict == "alive"
    assert result.signal == "refetch_ok"


@pytest.mark.parametrize(
    "body",
    [
        b'{"jobPostingInfo": {"title": "Engineer", "canApply": false}}',
        b'{"hiringOrganization": {}}',
        b"<html>not json</html>",
        b"[]",
    ],
)
@respx.mock
def test_a_cxs_200_without_a_live_posting_is_unknown(tmp_path: Path, body: bytes) -> None:
    """Never `alive`: on the death-probe path an `alive` RESETS earned strikes."""
    respx.get(WD_CXS).mock(return_value=httpx.Response(200, content=body))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert result.verdict == "unknown"


# --- Oracle HCM: the requisition detail resource, never the page ---------------------------
#
# The page is a client-rendered shell. Measured 2026-10-27 against the detail resource (D-648):
# 33 of 40 scanner-proven-closed postings answered an empty `items`, 38 of 40 listed ones
# returned the requisition, and the 2 listed ones that answered empty were gone from their
# board's own search. A returned requisition with a null `ExternalPostedStartDate` was listed.

ORA_ID = "26012119"
ORA_PAGE = f"https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/{ORA_ID}"
ORA_DETAILS = (
    "https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
    "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=26012119,siteNumber=CX_1"
)


@pytest.mark.parametrize(
    "page",
    [
        ORA_PAGE,
        ORA_PAGE + "?utm_medium=jobboard",
        ORA_PAGE.replace("/job/", "/requisitions/preview/"),
        ORA_PAGE.replace("/job/", "/requisitions/job/"),
        ORA_PAGE.replace("/hcmUI/CandidateExperience/", "/hcmui/candidateexperience/"),
    ],
)
def test_an_oracle_posting_page_maps_to_its_details_resource(page: str) -> None:
    from boardwatch.providers.oraclehcm import details_url_for_page  # noqa: PLC0415

    assert details_url_for_page(page) == ORA_DETAILS


ORA_SITELESS = "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/26012119"
ORA_DETAILS_NO_SITE = ORA_DETAILS.removesuffix(",siteNumber=CX_1")


@pytest.mark.parametrize(
    "page",
    [
        ORA_SITELESS,
        ORA_SITELESS + "/",
        ORA_SITELESS + "?utm_medium=jobboard",
        ORA_SITELESS.replace(".com/", ".com:443/").replace("/en/", "/sv/"),
    ],
)
def test_a_siteless_oracle_page_is_asked_without_a_site(page: str) -> None:
    """T282: the resource ignores `siteNumber` (278 of 278 alike, 2026-12-01), so a page that
    names none is asked with none, never with a guessed one."""
    from boardwatch.providers.oraclehcm import details_url_for_page  # noqa: PLC0415

    assert details_url_for_page(page) == ORA_DETAILS_NO_SITE


DELL_SITELESS = "https://enterpriseplatform.dell.com:443/hcmUI/CandidateExperience/en/job/300414"


def test_a_siteless_page_on_a_known_oracle_front_end_is_asked_its_resource() -> None:
    """T382: `enterpriseplatform.dell.com` is Oracle HCM on the employer's own domain. Measured
    2026-12-01 (4 of 4 listed ids answered, a missing id empty) and again 2026-12-07 (an open id
    answered one item, a missing id none), exactly as on Oracle's own hosts."""
    from boardwatch.providers.oraclehcm import details_url_for_page  # noqa: PLC0415

    assert details_url_for_page(DELL_SITELESS) == (
        "https://enterpriseplatform.dell.com/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=300414"
    )


@pytest.mark.parametrize(
    ("status", "content", "verdict", "signal"),
    [
        (404, b"", "unknown", "refetch_error"),
        (410, b"", "unknown", "refetch_error"),
        (200, b'{"items":[],"count":0}', "dead", "oracle_unposted"),
        (200, b'{"items":[{"Title":"Engineer"}]}', "alive", "refetch_ok"),
    ],
)
@respx.mock
def test_a_front_end_404_is_unknown_and_only_an_empty_answer_strikes(
    tmp_path: Path, status: int, content: bytes, verdict: str, signal: str
) -> None:
    """T382 follow-up (b): Dell's front end answers a missing requisition with an empty `items`
    (measured 2026-12-01 and 2026-12-07), so a 404 there is the front end no longer proxying the
    resource. Read as a death, it would strike every Dell posting at once. Oracle's own hosts keep
    their 404 (`test_an_oracle_non_200_follows_the_page_rules`)."""
    from boardwatch.providers.oraclehcm import details_url_for_page  # noqa: PLC0415

    details = details_url_for_page(DELL_SITELESS)
    assert details is not None
    respx.get(details).mock(return_value=httpx.Response(status, content=content))

    result = build_prober(_settings(tmp_path))(42, DELL_SITELESS)

    assert (result.verdict, result.signal) == (verdict, signal)


@pytest.mark.parametrize(
    "url",
    [
        # site-less, but a custom domain: a host that is not Oracle answers the resource 404
        "https://careers.acme.example/hcmUI/CandidateExperience/en/job/26012119",
        # T382's allow-list is exact hosts: a label added before or after a known front end is not it
        "https://careers.enterpriseplatform.dell.com/hcmUI/CandidateExperience/en/job/300414",
        "https://enterpriseplatform.dell.com.acme.example/hcmUI/CandidateExperience/en/job/300414",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/R271283",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/requisitions/preview/1",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/1/apply",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/abc",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1/apply",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/requisitions/1",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/C;X/job/1",
        # The site lands in the finder unescaped, so anything outside a plain identifier could
        # change what is asked (`&offset=` would page past the answer, `+` reads as a space).
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX+1/job/1",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1&offset=9/job/1",
        "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX%261/job/1",
        "https://notoraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1",
        "https://acme.example/redirect?rx_url=https%3A%2F%2Facme.fa.us2.oraclecloud.com%2Fx",
    ],
)
def test_anything_else_keeps_the_page_probe_on_oracle(url: str) -> None:
    from boardwatch.providers.oraclehcm import details_url_for_page  # noqa: PLC0415

    assert details_url_for_page(url) is None


@respx.mock
def test_an_oracle_page_is_never_fetched_its_details_resource_is(tmp_path: Path) -> None:
    page = respx.get(ORA_PAGE).mock(return_value=httpx.Response(200))
    details = respx.get(ORA_DETAILS).mock(
        return_value=httpx.Response(200, content=b'{"items":[{"Title":"Engineer"}]}')
    )

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert not page.called
    assert details.call_count == 1
    assert details.calls[0].request.headers["accept"] == "application/json"
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_a_siteless_oracle_page_is_never_fetched_its_details_resource_is(tmp_path: Path) -> None:
    page = respx.get(ORA_SITELESS).mock(return_value=httpx.Response(200))
    details = respx.get(ORA_DETAILS_NO_SITE).mock(
        return_value=httpx.Response(200, content=b'{"items":[],"count":0}')
    )

    result = build_prober(_settings(tmp_path))(42, ORA_SITELESS)

    assert not page.called
    assert details.call_count == 1
    assert (result.verdict, result.signal) == ("dead", "oracle_unposted")


def _recruitics(inner: str) -> str:
    from urllib.parse import quote  # noqa: PLC0415

    return f"https://jsv3.recruitics.com/redirect?rx_cid=1&rx_jobId=2&rx_url={quote(inner, safe='')}"


def test_a_stored_url_that_does_not_parse_is_UNKNOWN_and_never_raises(  # noqa: N802
    tmp_path: Path,
) -> None:
    """The death sweep calls the prober with no handler around it, so a raise ends the sweep."""
    result = build_prober(_settings(tmp_path))(42, "https://[")

    assert result.verdict == "unknown"


def test_a_recruitics_wrapper_with_a_blank_second_target_is_not_unwrapped() -> None:
    from boardwatch.lanes.dereference import unwrapped_redirect  # noqa: PLC0415

    target = _recruitics(WD_PAGE).split("rx_url=")[1]
    wrapped = f"https://jsv3.recruitics.com/redirect?rx_url=&rx_url={target}"
    assert unwrapped_redirect(wrapped) == wrapped


@pytest.mark.parametrize(
    ("inner", "asked"),
    [
        (ORA_PAGE + "?rx_a=0&rx_ch=jobp4p", ORA_DETAILS),
        (WD_PAGE, WD_CXS),
    ],
)
@respx.mock
def test_a_recruitics_wrapped_api_page_is_asked_through_its_api(
    tmp_path: Path, inner: str, asked: str
) -> None:
    """T282: the wrapper redirects to `rx_url`, so probing it can never strike; the Workday or
    Oracle page inside is asked as if it had been stored bare."""
    wrapper = respx.get(url__startswith="https://jsv3.recruitics.com/").mock(
        return_value=httpx.Response(404)
    )
    api = respx.get(asked).mock(return_value=httpx.Response(403, content=S22_BODY))

    build_prober(_settings(tmp_path))(42, _recruitics(inner))

    assert not wrapper.called
    assert api.call_count == 1


@pytest.mark.parametrize(
    "inner",
    [
        "https://jobs.example.test/en-us/details/200353151-0836",
        "https://[",  # not a URL: the mappers would raise on it
    ],
)
@respx.mock
def test_a_recruitics_wrapped_page_without_an_api_keeps_the_wrapper_probe(
    tmp_path: Path, inner: str
) -> None:
    wrapped = _recruitics(inner)
    wrapper = respx.get(wrapped).mock(return_value=httpx.Response(200))
    page = respx.get(url__startswith="https://jobs.example.test/").mock(
        return_value=httpx.Response(404)
    )

    result = build_prober(_settings(tmp_path))(42, wrapped)

    assert wrapper.call_count == 1
    assert not page.called
    assert result.verdict == "alive"


@pytest.mark.parametrize(
    "inner",
    [
        "https://careers.rtx.com/global/en/job/01858796?rx_a=0&rx_ch=jobp4p",
        "https://careers.chewy.com/us/en/job/R30810/Staff-Technical-Product-Manager?rx_a=0",
    ],
    ids=["rtx", "chewy"],
)
@pytest.mark.parametrize(
    ("answer", "verdict", "signal"),
    [(410, "dead", "refetch_gone"), (200, "alive", None), (404, "unknown", "refetch_error")],
)
@respx.mock
def test_a_recruitics_wrapped_page_on_a_host_that_answers_410_is_asked_directly(
    tmp_path: Path, inner: str, answer: int, verdict: str, signal: str | None
) -> None:
    """T382 part (1): `careers.rtx.com` and `careers.chewy.com` answer 410 for a closed or
    unknown job and 200 for a live one (measured 2026-12-07). Asked through the wrapper, that
    410 arrives after a redirect and can never strike; asked directly it is `refetch_gone`.
    A 404 was never measured for a dead job there, so it strikes nothing (T382 follow-up a)."""
    wrapper = respx.get(url__startswith="https://jsv3.recruitics.com/").mock(
        return_value=httpx.Response(200)
    )
    page = respx.get(url__startswith=f"https://{httpx.URL(inner).host}/").mock(
        return_value=httpx.Response(answer)
    )

    result = build_prober(_settings(tmp_path))(42, _recruitics(inner))

    assert not wrapper.called
    assert page.call_count == 1
    assert result.verdict == verdict
    if signal is not None:
        assert result.signal == signal


SAIC_PAGE = "https://jobs.saic.com/jobs/18218627-cloud-gis-administrator?bid=336&rx_a=0"
# The markup measured on `jobs.saic.com` (D-751), not the module's constants: a changed constant
# must fail here rather than move the expectation with it.
SAIC_CLOSED = b"<html><h4>This job posting is no longer active.</h4></html>"
SAIC_OPEN = b'<html><script>{"datePosted" : "2026-12-09"}</script>Apply Now</html>'


@pytest.mark.parametrize(
    ("body", "verdict", "signal"),
    [
        (SAIC_CLOSED, "dead", "page_marked_closed"),
        (SAIC_OPEN, "alive", "refetch_ok"),
        # Open markup vetoes the heading, wherever the heading came from.
        (SAIC_CLOSED + SAIC_OPEN, "alive", "refetch_ok"),
        # The heading's words without its markup (a description quoting it) are not the marker.
        (b"<p>This job posting is no longer active.</p>", "alive", "refetch_ok"),
    ],
    ids=["closed", "open", "vetoed", "prose"],
)
@respx.mock
def test_a_recruitics_wrapped_saic_page_is_read_for_its_closed_marking(
    tmp_path: Path, body: bytes, verdict: str, signal: str
) -> None:
    """T382 part (1), D-751: a closed SAIC job answers 200 at its own URL with the heading."""
    wrapper = respx.get(url__startswith="https://jsv3.recruitics.com/").mock(
        return_value=httpx.Response(200)
    )
    page = respx.get(SAIC_PAGE).mock(return_value=httpx.Response(200, content=body))

    result = build_prober(_settings(tmp_path))(42, _recruitics(SAIC_PAGE))

    assert not wrapper.called
    assert page.call_count == 1
    assert (result.verdict, result.signal) == (verdict, signal)


@pytest.mark.parametrize(
    ("location", "body", "verdict", "signal"),
    [
        ("https://jobs.saic.com/?job_not_found=true&=&bid=4884", b"<html/>", "dead",
         "page_marked_closed"),
        ("https://jobs.saic.com/?job_not_found=false", b"<html/>", "alive", "refetch_ok"),
        ("https://other.example/?job_not_found=true", b"<html/>", "alive", "refetch_ok"),
        # A closed heading on a page other than the one asked is not this job's.
        ("https://jobs.saic.com/jobs/1-other", SAIC_CLOSED, "unknown",
         "refetch_gone_after_redirect"),
    ],
    ids=["not-found", "other-value", "other-host", "other-job"],
)
@respx.mock
def test_a_saic_redirect_is_dead_only_to_its_own_not_found_page(
    tmp_path: Path, location: str, body: bytes, verdict: str, signal: str
) -> None:
    respx.get(SAIC_PAGE).mock(return_value=httpx.Response(301, headers={"Location": location}))
    respx.get(location).mock(return_value=httpx.Response(200, content=body))

    result = build_prober(_settings(tmp_path))(42, _recruitics(SAIC_PAGE))

    assert (result.verdict, result.signal) == (verdict, signal)


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
def test_a_saic_gone_status_is_unknown_because_none_was_measured(
    tmp_path: Path, status: int
) -> None:
    respx.get(SAIC_PAGE).mock(return_value=httpx.Response(status))

    result = build_prober(_settings(tmp_path))(42, _recruitics(SAIC_PAGE))

    assert (result.verdict, result.signal) == ("unknown", "refetch_error")


# One excerpt per host, copied from pages fetched 2026-12-10 and 2026-12-12: (job URL, closed, open).
MARKED_PAGES = {
    "indeed": (
        "https://www.indeed.com/viewjob?jk=1",
        b'<h3 class="css-1">This job has expired on Indeed</h3><script>{"expired":true}</script>',
        b'<script>{"expired":false}</script>',
    ),
    "jobright": (
        "https://jobright.ai/jobs/info/1",
        b'<div class="ant-space-item">This job has closed.</div><script>{"isDeleted":true}</script>',
        b'<script>{"industryMatchingScores":[],"isDeleted":false,"jdLogo":""}</script>',
    ),
    "paylocity": (
        "https://recruiting.paylocity.com/Recruiting/Jobs/Details/1",
        b'<div class="badjob">\r\n  <h3>We\'re sorry, that job does not exist',
        b'{"@context":"https://schema.org","@type":"JobPosting","title":"AI Engineer"}',
    ),
    "taleo": (
        "https://phh.tbe.taleo.net/phh03/ats/careers/v2/viewRequisition?org=X&rid=1",
        b'<span class="text-danger" aria-label="This job has moved or is no longer available. Please',
        b'"@context" : "http://schema.org",\n"@type" : "JobPosting"',
    ),
    "wipro": (
        "https://careers.wipro.com/job/Software-Engineer/1-en_US",
        b'<p class="jobErrMsg"><strong>You can\'t view this job',
        b'<div itemscope="itemscope" itemtype="http://schema.org/JobPosting">',
    ),
    "paycor": (
        "https://recruitingbypaycor.com/career/JobIntroduction.action?clientId=1&id=2",
        b'<table id="gnewtonConfirmation"><td>Sorry, this job is no longer active. You can view',
        b'<div id="highlight"><table id="gnewtonJobDescription" >',
    ),
}


@pytest.mark.parametrize(("url", "closed", "open_"), MARKED_PAGES.values(), ids=MARKED_PAGES)
@respx.mock
def test_a_marked_host_is_read_for_its_own_closed_marking(
    tmp_path: Path, url: str, closed: bytes, open_: bytes
) -> None:
    for body, want in (
        (closed, ("dead", "page_marked_closed")),
        (open_, ("alive", "refetch_ok")),
        (closed + open_, ("alive", "refetch_ok")),
        (b"<p>no marking at all</p>", ("alive", "refetch_ok")),
    ):
        respx.get(url).mock(return_value=httpx.Response(200, content=body))
        result = build_prober(_settings(tmp_path))(42, url)
        assert (result.verdict, result.signal) == want
    # These hosts keep the ordinary meaning of a gone-status; only SAIC, unmeasured, does not.
    respx.get(url).mock(return_value=httpx.Response(404))
    assert build_prober(_settings(tmp_path))(42, url).signal == "refetch_gone"


@respx.mock
def test_jobrights_bot_check_says_nothing_about_the_job(tmp_path: Path) -> None:
    """A 200 whose title is the site's bot check, as served on 2026-12-28. `alive` would clear the
    strike of a job that is closed."""
    url = "https://jobright.ai/jobs/info/1"
    page = b"<!doctype html><head><title>Security check | Jobright</title></head>"
    respx.get(url).mock(return_value=httpx.Response(200, content=page))

    result = build_prober(_settings(tmp_path))(42, url)

    assert (result.verdict, result.signal) == ("unknown", "refetch_error")


@respx.mock
def test_a_closed_marking_on_another_jobs_page_is_unknown(tmp_path: Path) -> None:
    """Indeed, Taleo and Paycor name the job in the query, so the path alone does not say which
    job the page that answered is about."""
    url, closed, _ = MARKED_PAGES["indeed"]
    other = url.replace("jk=1", "jk=2")
    respx.get(url).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(return_value=httpx.Response(200, content=closed))

    result = build_prober(_settings(tmp_path))(42, url)

    assert (result.verdict, result.signal) == ("unknown", "refetch_gone_after_redirect")


@pytest.mark.parametrize(
    ("location", "want"),
    [
        ("https://recruiting.paylocity.com/Recruiting/Jobs/JobNotFound",
         ("dead", "page_marked_closed")),
        ("https://recruiting.paylocity.com/Recruiting/Jobs/All/1", ("alive", "refetch_ok")),
    ],
    ids=["not-found", "other-page"],
)
@respx.mock
def test_paylocity_sends_a_gone_job_to_its_not_found_page(
    tmp_path: Path, location: str, want: tuple[str, str]
) -> None:
    page = MARKED_PAGES["paylocity"][0]
    respx.get(page).mock(return_value=httpx.Response(302, headers={"Location": location}))
    respx.get(location).mock(return_value=httpx.Response(200, content=b"<html/>"))

    result = build_prober(_settings(tmp_path))(42, page)

    assert (result.verdict, result.signal) == want


GREENHOUSE_PAGE = "https://job-boards.greenhouse.io/affirm/jobs/8201469003?gh_src=abc"
GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/affirm/jobs/8201469003"


@pytest.mark.parametrize(
    ("status", "body", "want"),
    [
        (404, b'{"status":404,"error":"Job not found"}', ("dead", "greenhouse_unposted")),
        (200, b'{"id":8201469003,"title":"Engineer"}', ("alive", "refetch_ok")),
        (200, b'{"id":1,"title":"Engineer"}', ("unknown", "refetch_error")),
        (200, b"<html>a wall</html>", ("unknown", "refetch_error")),
        (404, b"<html>a CDN page</html>", ("unknown", "refetch_error")),
        (429, b"{}", ("unknown", "refetch_error")),
        (403, b"{}", ("unknown", "refetch_error")),
        (503, b"{}", ("unknown", "refetch_error")),
    ],
    ids=["closed", "open", "other-job", "wall", "cdn-404", "throttled", "forbidden", "down"],
)
@pytest.mark.parametrize("host", ["job-boards.greenhouse.io", "boards.greenhouse.io"])
@respx.mock
def test_a_hosted_greenhouse_page_is_asked_through_the_job_resource(
    tmp_path: Path, status: int, body: bytes, want: tuple[str, str], host: str
) -> None:
    """The page redirects a closed job to its board with a 200, so it must not be what decides."""
    page = respx.get(url__startswith=f"https://{host}/").mock(return_value=httpx.Response(200))
    respx.get(GREENHOUSE_API).mock(return_value=httpx.Response(status, content=body))

    result = build_prober(_settings(tmp_path))(
        42, GREENHOUSE_PAGE.replace("job-boards.greenhouse.io", host)
    )

    assert not page.called
    assert (result.verdict, result.signal) == want


@respx.mock
def test_a_greenhouse_not_found_reached_through_a_redirect_is_not_a_death(tmp_path: Path) -> None:
    """T417: the one answer that closes is the job resource's own 404 for the URL asked."""
    other = "https://boards-api.greenhouse.io/v1/boards/affirm/jobs/1"
    respx.get(GREENHOUSE_API).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(
        return_value=httpx.Response(404, content=b'{"status":404,"error":"Job not found"}')
    )

    result = build_prober(_settings(tmp_path))(42, GREENHOUSE_PAGE)

    assert (result.verdict, result.signal) == ("unknown", "refetch_gone_after_redirect")


@pytest.mark.parametrize(
    "url",
    [
        "https://job-boards.eu.greenhouse.io/acme/jobs/1",
        "https://job-boards.greenhouse.io/affirm",
        "https://boards.greenhouse.io/embed/job_app?for=acme&token=1",
        "https://job-boards.greenhouse.io.example.test/acme/jobs/1",
    ],
)
@respx.mock
def test_an_unmeasured_greenhouse_shape_keeps_the_page_probe(tmp_path: Path, url: str) -> None:
    page = respx.get(url).mock(return_value=httpx.Response(200))

    assert build_prober(_settings(tmp_path))(42, url).verdict == "alive"
    assert page.called


APPLE_PAGE = "https://jobs.apple.com/en-us/details/200675156-3543/camera-engineer"


_APPLE_JOB_404 = {
    "status": 404, "statusText": "", "internal": False, "data": "", "__type": "RouteErrorResponse",
}


def _apple_page(loader: dict[str, object], errors: object = None) -> bytes:
    """A detail page carrying `loader` as its hydration data, built by the Apple contract test's
    own page builder; the listed and closed cases below use its captured blobs."""
    from tests.contract.test_apple import _page  # noqa: PLC0415

    return _page({"loaderData": loader, "actionData": None, "errors": errors})


def _apple_capture(name: str) -> bytes:
    from tests.contract.test_apple import _fx, _page  # noqa: PLC0415

    return _page(_fx(name))


@pytest.mark.parametrize(
    ("body", "verdict", "signal"),
    [
        (_apple_capture("detail_normal.json"), "alive", "refetch_ok"),
        (_apple_capture("detail_missing.json"), "dead", "apple_unposted"),
        # Neither shape measured: no evidence either way, and earned strikes stay.
        (_apple_page({"root": {}, "search": {}}), "unknown", "refetch_error"),
        # A route that failed to load: root-only data with an error recorded. An outage.
        (
            _apple_page({"root": {}}, {"routes/details": {"message": "upstream timeout"}}),
            "unknown", "refetch_error",
        ),
        # The route's own 404 for the job: what all 9 closed pages of 2026-12-10 carried.
        (
            _apple_page({"root": {}}, {"jobDetails": _APPLE_JOB_404}),
            "dead", "apple_unposted",
        ),
        (
            _apple_page({"root": {}}, {"jobDetails": {**_APPLE_JOB_404, "status": 500}}),
            "unknown", "refetch_error",
        ),
        (
            _apple_page({"root": {}}, {"jobDetails": _APPLE_JOB_404, "root": {"status": 500}}),
            "unknown", "refetch_error",
        ),
        (b"<html>a wall with no hydration blob</html>", "unknown", "refetch_error"),
    ],
    ids=[
        "listed", "closed", "other-shape", "route-error", "job-404", "job-500", "job-404-and-more",
        "wall",
    ],
)
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "recruitics"])
@respx.mock
def test_an_apple_detail_page_is_read_for_its_job_details(
    tmp_path: Path, body: bytes, verdict: str, signal: str, wrapped: bool
) -> None:
    """T382, D-753: 6 of 6 listed Apple postings carried `jobDetails`, 5 of 5 closed ones only
    `root`. A Recruitics-wrapped Apple page is asked directly, never through the wrapper."""
    wrapper = respx.get(url__startswith="https://jsv3.recruitics.com/").mock(
        return_value=httpx.Response(200)
    )
    page = respx.get(APPLE_PAGE).mock(return_value=httpx.Response(200, content=body))

    result = build_prober(_settings(tmp_path))(
        42, _recruitics(APPLE_PAGE) if wrapped else APPLE_PAGE
    )

    assert not wrapper.called
    assert page.call_count == 1
    assert (result.verdict, result.signal) == (verdict, signal)


@pytest.mark.parametrize(
    ("location", "verdict", "signal"),
    [
        # The site adds the slug to a bare id: the same position, so its answer stands.
        ("https://jobs.apple.com/en-us/details/200675156-3543/camera-engineer?team=HRDWR", "dead",
         "apple_unposted"),
        ("https://jobs.apple.com/en-us/details/200000001-0836/other-role", "unknown",
         "refetch_gone_after_redirect"),
        ("https://jobs.apple.com/en-us/search", "unknown", "refetch_gone_after_redirect"),
    ],
    ids=["same-position", "other-position", "search"],
)
@respx.mock
def test_an_apple_page_without_job_details_is_dead_only_for_the_position_asked(
    tmp_path: Path, location: str, verdict: str, signal: str
) -> None:
    bare = "https://jobs.apple.com/en-us/details/200675156-3543"
    respx.get(bare).mock(return_value=httpx.Response(301, headers={"Location": location}))
    respx.get(location).mock(
        return_value=httpx.Response(200, content=_apple_capture("detail_missing.json"))
    )

    result = build_prober(_settings(tmp_path))(42, _recruitics(bare))

    assert (result.verdict, result.signal) == (verdict, signal)


@respx.mock
def test_an_oracle_details_answer_with_no_items_is_DEAD(tmp_path: Path) -> None:  # noqa: N802
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(200, content=b'{"items":[],"count":0}'))

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert result.verdict == "dead"
    assert result.signal == "oracle_unposted"


@respx.mock
def test_an_unposted_looking_requisition_that_is_returned_is_ALIVE(  # noqa: N802
    tmp_path: Path,
) -> None:
    """A null `ExternalPostedStartDate` was measured on a posting its board still listed."""
    body = b'{"items":[{"Title":"Technician","ExternalPostedStartDate":null}]}'
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(200, content=body))

    assert build_prober(_settings(tmp_path))(42, ORA_PAGE).verdict == "alive"


@pytest.mark.parametrize(
    "body", [b"<html>challenge</html>", b'{"count":0}', b'{"items":null}', b"[]"]
)
@respx.mock
def test_an_oracle_200_without_an_items_list_is_unknown(tmp_path: Path, body: bytes) -> None:
    """A WAF page or a changed payload is not evidence either way."""
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(200, content=body))

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert result.verdict == "unknown"
    assert result.withholds is False


@respx.mock
def test_an_oracle_empty_answer_reached_through_a_redirect_is_served(tmp_path: Path) -> None:
    respx.get(ORA_DETAILS).mock(
        return_value=httpx.Response(302, headers={"Location": "https://other.example/x"})
    )
    respx.get("https://other.example/x").mock(
        return_value=httpx.Response(200, content=b'{"items":[]}')
    )

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert result.verdict == "unknown"
    assert result.signal == "refetch_gone_after_redirect"


@pytest.mark.parametrize(("status", "verdict"), [(404, "dead"), (403, "unknown"), (500, "unknown")])
@respx.mock
def test_an_oracle_non_200_follows_the_page_rules(
    tmp_path: Path, status: int, verdict: str
) -> None:
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(status))

    assert build_prober(_settings(tmp_path))(42, ORA_PAGE).verdict == verdict


@pytest.mark.parametrize(
    "moved_to",
    [
        ORA_DETAILS.replace("Id=26012119", "Id=99999999"),
        ORA_DETAILS.replace("siteNumber=CX_1", "siteNumber=CX_2"),
    ],
)
@respx.mock
def test_an_oracle_empty_answer_for_a_different_requisition_is_served(
    tmp_path: Path, moved_to: str
) -> None:
    """The requisition's identity is in the QUERY, so a redirect that changes only the query is
    still an answer about something else."""
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(302, headers={"Location": moved_to}))
    respx.get(moved_to).mock(return_value=httpx.Response(200, content=b'{"items":[]}'))

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert result.verdict == "unknown"
    assert result.signal == "refetch_gone_after_redirect"


# --- LinkedIn guest endpoint (D-653) -------------------------------------------------------------

LI_VIEW = (
    "https://www.linkedin.com/jobs/view/software-engineer-new-grad-at-acme-4458214586"
    "?position=2&pageNum=0&refId=abc%3D%3D"
)
LI_GUEST = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4458214586"


def _li_prober(tmp_path: Path):  # type: ignore[no-untyped-def]
    """The prober for a user who enabled the LinkedIn lane, the only user it asks the guest
    endpoint for (D-290, D-653)."""
    return build_prober(_settings(tmp_path, lanes_enabled=("linkedin",)))


def _li_body(*, closed: bool | None, description: str | None = None) -> bytes:
    """A guest answer: `closed=None` serves no top card at all (a wall or an error shell)."""
    card = search_cards()[0]
    top = "" if closed is None else top_card_html(card, closed=closed)
    return job_posting_html(card, body=description, top_card=top).encode()


@pytest.mark.parametrize(
    "view",
    [
        LI_VIEW,
        "https://www.linkedin.com/jobs/view/4458214586",
        "https://www.linkedin.com/jobs/view/4458214586/",
        "https://uk.linkedin.com/jobs/view/4458214586",
    ],
)
def test_a_linkedin_job_view_url_maps_to_its_guest_posting(view: str) -> None:
    from boardwatch.lanes.linkedin import guest_posting_url  # noqa: PLC0415

    assert guest_posting_url(view) == LI_GUEST


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/jobs/search/?currentJobId=4458214586",
        "https://www.linkedin.com/company/acme",
        "https://notlinkedin.com/jobs/view/4458214586",
        "https://boards.example.test/jobs/view/4458214586",
    ],
)
def test_anything_else_is_not_mapped_to_the_guest_endpoint(url: str) -> None:
    from boardwatch.lanes.linkedin import guest_posting_url  # noqa: PLC0415

    assert guest_posting_url(url) is None


@respx.mock
def test_a_linkedin_view_page_is_never_fetched_its_guest_posting_is(tmp_path: Path) -> None:
    """The page answers 200 for a closed job, so asking it could only ever say `alive`."""
    page = respx.get(url__startswith="https://www.linkedin.com/jobs/view/").mock(
        return_value=httpx.Response(200)
    )
    guest = respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=False)))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert not page.called
    assert guest.call_count == 1
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_a_linkedin_top_card_marked_closed_is_DEAD(tmp_path: Path) -> None:  # noqa: N802
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=True)))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert result.verdict == "dead"
    assert result.signal == "linkedin_closed"


@respx.mock
def test_the_closed_class_inside_a_description_is_not_a_death(tmp_path: Path) -> None:
    """Only the top card is read. An open job whose description carries the class or the words
    is open: the description is employer text, and the marker is LinkedIn's markup."""
    description = (
        '<p class="closed-job__flavor--closed">No longer accepting applications from '
        "agencies.</p><p>closed-job__flavor--closed</p>"
    )
    respx.get(LI_GUEST).mock(
        return_value=httpx.Response(200, content=_li_body(closed=False, description=description))
    )

    assert _li_prober(tmp_path)(42, LI_VIEW).verdict == "alive"


@respx.mock
def test_the_closed_words_without_the_class_are_not_a_death(tmp_path: Path) -> None:
    body = _li_body(closed=False).replace(
        b"<h4", b"<p>No longer accepting applications</p><h4", 1
    )
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=body))

    assert _li_prober(tmp_path)(42, LI_VIEW).verdict == "alive"


@respx.mock
def test_a_linkedin_200_without_a_top_card_is_unknown(tmp_path: Path) -> None:
    """A login wall or an error shell. `alive` here would clear earned strikes."""
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=None)))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert (result.verdict, result.signal) == ("unknown", "refetch_error")


@respx.mock
def test_a_job_linkedin_removed_is_gone(tmp_path: Path) -> None:
    """T467: an empty 404. 15 of 15 such jobs read "removed" signed in, 2026-12-22."""
    respx.get(LI_GUEST).mock(return_value=httpx.Response(404))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert (result.verdict, result.signal) == ("dead", "refetch_gone")
    assert result.linkedin_guest is not None and result.linkedin_guest.status_code == 404


@respx.mock
def test_linkedins_error_page_says_nothing_about_a_job(tmp_path: Path) -> None:
    """A path LinkedIn does not serve answers 404 WITH its page: a moved endpoint closes no lead."""
    page = b"<!DOCTYPE html><html><title>Page not found | LinkedIn</title></html>"
    respx.get(LI_GUEST).mock(return_value=httpx.Response(404, content=page))

    assert _li_prober(tmp_path)(42, LI_VIEW).verdict == "unknown"


@respx.mock
def test_an_empty_404_reached_through_a_redirect_is_served(tmp_path: Path) -> None:
    other = "https://www.linkedin.com/x"
    respx.get(LI_GUEST).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(return_value=httpx.Response(404))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert (result.verdict, result.signal) == ("unknown", "refetch_gone_after_redirect")


@pytest.mark.parametrize("status", [410, 429, 999, 403, 500])
@respx.mock
def test_every_other_linkedin_guest_non_200_is_unknown(tmp_path: Path, status: int) -> None:
    """A 429 or 999 is LinkedIn rate-limiting and says nothing about the job."""
    respx.get(LI_GUEST).mock(return_value=httpx.Response(status))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert result.verdict == "unknown"
    assert result.withholds is False


@respx.mock
def test_a_linkedin_closed_card_reached_through_a_redirect_is_served(tmp_path: Path) -> None:
    respx.get(LI_GUEST).mock(
        return_value=httpx.Response(302, headers={"Location": "https://www.linkedin.com/x"})
    )
    respx.get("https://www.linkedin.com/x").mock(
        return_value=httpx.Response(200, content=_li_body(closed=True))
    )

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert result.verdict == "unknown"
    assert result.signal == "refetch_gone_after_redirect"


@respx.mock
def test_without_the_linkedin_lane_the_guest_endpoint_is_never_asked(tmp_path: Path) -> None:
    """The guest endpoint is the LinkedIn lane's opt-in request (D-290). A user who has not
    enabled the lane keeps the page probe for a LinkedIn URL another source brought in."""
    page = respx.get(url__startswith="https://www.linkedin.com/jobs/view/").mock(
        return_value=httpx.Response(200)
    )
    guest = respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=True)))

    result = build_prober(_settings(tmp_path))(42, LI_VIEW)

    assert not guest.called
    assert page.call_count == 1
    assert result.verdict == "alive"


@pytest.mark.parametrize(
    "klass",
    ["closed-job__flavor--closed-x", "x-closed-job__flavor--closed", "xclosed-job__flavor--closed"],
)
@respx.mock
def test_only_the_exact_closed_class_token_is_a_death(tmp_path: Path, klass: str) -> None:
    body = _li_body(closed=False).replace(b"<h4", f'<span class="a {klass} b"></span><h4'.encode(), 1)
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=body))

    assert _li_prober(tmp_path)(42, LI_VIEW).verdict == "alive"


@pytest.mark.parametrize("klass", ["closed-job__flavor--closed", "a closed-job__flavor--closed b"])
@respx.mock
def test_the_closed_class_token_among_others_is_a_death(tmp_path: Path, klass: str) -> None:
    body = _li_body(closed=False).replace(b"<h4", f"<span class='{klass}'></span><h4".encode(), 1)
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=body))

    assert _li_prober(tmp_path)(42, LI_VIEW).signal == "linkedin_closed"


@respx.mock
def test_a_title_carrying_the_description_class_name_cannot_hide_a_closure(
    tmp_path: Path,
) -> None:
    """The top card ends at the description's CLASS ATTRIBUTE, not at the first occurrence of its
    name, which a title can carry as text."""
    from dataclasses import replace  # noqa: PLC0415

    card = replace(search_cards()[0], title="Frontend Engineer - show-more-less-html")
    body = job_posting_html(card, top_card=top_card_html(card, closed=True)).encode()
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=body))

    assert _li_prober(tmp_path)(42, LI_VIEW).signal == "linkedin_closed"


@pytest.mark.parametrize(
    ("lanes", "asks"), [((), False), (("jobapps",), False), (("jobapps", "linkedin"), True)]
)
def test_the_guest_endpoint_is_asked_exactly_when_the_linkedin_lane_is_on(
    tmp_path: Path, lanes: tuple[str, ...], asks: bool
) -> None:
    from boardwatch.pipeline.liveness import asks_linkedin_guest  # noqa: PLC0415

    assert asks_linkedin_guest(_settings(tmp_path, lanes_enabled=lanes)) is asks


@pytest.mark.parametrize("status", [200, 404, 503, None])
@respx.mock
def test_guest_observation_records_response_or_transport_failure(tmp_path: Path, status: int | None) -> None:
    if status is None:
        respx.get(LI_GUEST).mock(side_effect=httpx.ConnectError("HTTP 404"))
    else:
        respx.get(LI_GUEST).mock(return_value=httpx.Response(status, content=_li_body(closed=False)))
    result = _li_prober(tmp_path)(42, LI_VIEW)
    assert result.linkedin_guest is not None
    assert result.linkedin_guest.status_code == status


@respx.mock
def test_lane_off_has_no_guest_observation(tmp_path: Path) -> None:
    respx.get(LI_VIEW).mock(return_value=httpx.Response(200))
    assert build_prober(_settings(tmp_path))(42, LI_VIEW).linkedin_guest is None


# --- T382 part (2): a watched Eightfold board answers its own posting pages from the store ------
#
# `jobs.northropgrumman.com` answers the same 200 shell for a closed job, an unknown id and a
# live one, so the page can never answer. It is a watched board that closes its own postings
# through its listing, and the digits in its `careers/job/<digits>` URLs are its
# `provider_posting_id` (41,196 of 41,379 stored Eightfold rows). Expected values here are the
# ticket's rule, not the code's: closed -> dead/board_closed, open -> unknown, neither stored ->
# the page probe unchanged. No network: respx would raise on an unmocked route, and the routes
# below assert the fetcher was never called where the store answers.

NORTHROP_HOST = "jobs.northropgrumman.com"
NORTHROP_PAGE = f"https://{NORTHROP_HOST}/careers/job/1340075857047"


def _store_lookup(tmp_path: Path, *, status: str, slug: str = NORTHROP_HOST,
                  provider: str = "eightfold", pid: str = "1340075857047",
                  watched: bool = True, scan: tuple[str, int | None] | None = ("complete", 0)
                  ) -> BoardStatusLookup:
    """A throwaway store holding ONE board posting (and, unless `scan` is None, its board's
    latest `board_scans` row `(status, detail_deferred)`); returns the production lookup."""
    from datetime import UTC, datetime  # noqa: PLC0415

    from sqlalchemy import insert  # noqa: PLC0415

    from boardwatch.core.normalize import content_hash  # noqa: PLC0415
    from boardwatch.pipeline.liveness import engine_board_status  # noqa: PLC0415
    from boardwatch.store.db import ensure_schema, get_engine  # noqa: PLC0415
    from boardwatch.store.posting_blobs import insert_posting  # noqa: PLC0415
    from boardwatch.store.tables import board_scans, companies, jobs, runs  # noqa: PLC0415

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    now = datetime(2026, 12, 14, tzinfo=UTC).replace(tzinfo=None)
    with engine.begin() as conn:
        company_id = int(
            conn.execute(
                insert(companies).values(
                    name="Northrop Grumman", provider=provider, slug=slug,
                    source="registry", watched=watched,
                )
            ).inserted_primary_key[0]
        )
        job_id = int(
            conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0]
        )
        insert_posting(
            conn, company_id=company_id, job_id=job_id, provider_posting_id=pid,
            title="Engineer", normalized_title="engineer",
            url=f"https://{slug}/careers/job/{pid}",
            first_seen_at=now, last_seen_at=now, status=status,
            content_hash=content_hash("x"), body_text="x",
        )
        if scan is not None:
            run_id = int(
                conn.execute(
                    insert(runs).values(started_at=now, status="ok")
                ).inserted_primary_key[0]
            )
            conn.execute(
                insert(board_scans).values(
                    run_id=run_id, company_id=company_id, started_at=now,
                    finished_at=now, status=scan[0], postings_listed=1,
                    detail_deferred=scan[1], scan_kind="board",
                )
            )
    return engine_board_status(engine)


@respx.mock
def test_a_board_closed_posting_is_DEAD_from_the_store_with_no_network(tmp_path: Path) -> None:  # noqa: N802
    page = respx.get(NORTHROP_PAGE).mock(return_value=httpx.Response(200))
    lookup = _store_lookup(tmp_path, status="closed")

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert (result.verdict, result.signal) == ("dead", "board_closed")
    assert result.withholds is True
    assert not page.called  # the store answered; the page was never asked


@respx.mock
def test_a_board_open_posting_is_UNKNOWN_from_the_store_with_no_network(tmp_path: Path) -> None:  # noqa: N802
    """Open is not a fresh sighting: the Eightfold listing answers without refreshing, so an
    open stored row is no evidence the job is live and must not read `alive`."""
    page = respx.get(NORTHROP_PAGE).mock(return_value=httpx.Response(200))
    lookup = _store_lookup(tmp_path, status="open")

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert (result.verdict, result.signal) == ("unknown", "refetch_error")
    assert result.withholds is False
    assert not page.called


@respx.mock
def test_an_id_the_board_never_stored_falls_through_to_the_page_probe(tmp_path: Path) -> None:  # noqa: N802
    """CONTROL: no such posting -> today's behaviour. The page carries no boot blob, so the
    Eightfold page probe reads its 200 as `alive`, exactly as before this change."""
    page = respx.get(NORTHROP_PAGE).mock(
        return_value=httpx.Response(200, content=b"<html>no boot blob</html>")
    )
    lookup = _store_lookup(tmp_path, status="closed", pid="9999999999999")

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert page.called
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_a_host_that_is_not_a_watched_eightfold_board_keeps_the_page_probe(tmp_path: Path) -> None:
    """CONTROL: a VALID eightfold-shaped id (13 digits, the provider's 6-20 digit shape) on a
    host no watched eightfold company names. The digit shape must pass so the HOST predicate is
    what falls through: with `/careers/job/1` the shape alone refused before the host was ever
    consulted (Codex fix round 1, item 2 — vacuity)."""
    other = "https://careers.example.test/careers/job/1340075857047"
    page = respx.get(other).mock(
        return_value=httpx.Response(200, content=b"<html>no boot blob</html>")
    )
    lookup = _store_lookup(tmp_path, status="closed")

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, other)

    assert page.called
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_an_unwatched_eightfold_company_is_not_a_board_answer(tmp_path: Path) -> None:
    """The ticket scopes the store answer to a WATCHED company: only a board the scanner
    enumerates closes its own postings through its listing, so an unwatched `eightfold`
    company's stored status falls through to the page probe unchanged."""
    page = respx.get(NORTHROP_PAGE).mock(
        return_value=httpx.Response(200, content=b"<html>no boot blob</html>")
    )
    lookup = _store_lookup(tmp_path, status="closed", watched=False)

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert page.called
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_the_board_answer_tolerates_a_query_string(tmp_path: Path) -> None:
    page = respx.get(url__startswith=f"https://{NORTHROP_HOST}/").mock(
        return_value=httpx.Response(200)
    )
    lookup = _store_lookup(tmp_path, status="closed")

    for url in (NORTHROP_PAGE + "?code=JB-17946&domain=ngc.com",):
        result = build_prober(_settings(tmp_path), board_status=lookup)(42, url)
        assert (result.verdict, result.signal) == ("dead", "board_closed"), url
    assert not page.called


@respx.mock
def test_a_recruitics_wrapped_board_page_is_answered_from_the_store(tmp_path: Path) -> None:
    wrapper = respx.get(url__startswith="https://jsv3.recruitics.com/").mock(
        return_value=httpx.Response(200)
    )
    page = respx.get(url__startswith=f"https://{NORTHROP_HOST}/").mock(
        return_value=httpx.Response(200)
    )
    lookup = _store_lookup(tmp_path, status="closed")
    inner = NORTHROP_PAGE + "?code=JB-17946&domain=ngc.com&rx_a=0"

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, _recruitics(inner))

    assert (result.verdict, result.signal) == ("dead", "board_closed")
    assert not wrapper.called
    assert not page.called


@respx.mock
def test_a_pst_id_never_matches_digits(tmp_path: Path) -> None:
    """15 stored Eightfold rows carry a `pst_...` id instead of digits; the URL's digits must
    never be matched against one, so this falls through to the page probe."""
    page = respx.get(NORTHROP_PAGE).mock(
        return_value=httpx.Response(200, content=b"<html>no boot blob</html>")
    )
    lookup = _store_lookup(tmp_path, status="closed", pid="pst_8010000000000000")

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert page.called
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


@respx.mock
def test_an_uppercase_host_still_answers_from_the_store(tmp_path: Path) -> None:
    page = respx.get(url__startswith="https://").mock(return_value=httpx.Response(200))
    lookup = _store_lookup(tmp_path, status="closed")
    url = "https://Jobs.NorthropGrumman.COM/careers/job/1340075857047"

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, url)

    assert (result.verdict, result.signal) == ("dead", "board_closed")
    assert not page.called


@pytest.mark.parametrize(
    ("scan", "label"),
    [
        (("complete", 3), "complete-with-deferred"),
        (("partial", 0), "partial"),
        (("complete", None), "deferred-null"),
        (None, "no-scan-at-all"),
    ],
    ids=["complete-with-deferred-3", "partial", "detail-deferred-null", "no-scan"],
)
@respx.mock
def test_a_closed_row_is_unknown_when_the_latest_scan_is_not_clean(
    tmp_path: Path, scan: tuple[str, int | None] | None, label: str
) -> None:
    """Fix round 1, item 1 (BLOCKER): a board posting that closed and later REAPPEARS in the
    listing but is deferred by the detail budget (`eightfold.py` past `detail_budget`) is never
    re-applied — `scan/apply.py::_reset_listed_but_unrefreshed` resets only OPEN rows — so it
    stays `closed` in the store while the job is LIVE. The store therefore answers
    `board_closed` ONLY when the board's latest `board` scan is `complete` with
    `detail_deferred = 0` (NULL counts as unknown, not 0); every other latest-scan shape reads
    `unknown`, same as an open posting, and asks no network. Measured: Northrop deferred 0 on
    each of its last 12 scans, so the guard costs nothing there."""
    page = respx.get(NORTHROP_PAGE).mock(return_value=httpx.Response(200))
    lookup = _store_lookup(tmp_path, status="closed", scan=scan)

    result = build_prober(_settings(tmp_path), board_status=lookup)(42, NORTHROP_PAGE)

    assert (result.verdict, result.signal) == ("unknown", "refetch_error"), label
    assert result.withholds is False
    assert not page.called


def _store_lookup_duplicate_slugs(tmp_path: Path) -> BoardStatusLookup:
    """Two watched eightfold companies whose slugs differ only by case, each holding the SAME
    provider_posting_id — one closed, one open. Reachable: `UNIQUE(provider, slug)` is
    case-sensitive, and the store documents such case-variant pairs (`store/queries.py`)."""
    from datetime import UTC, datetime  # noqa: PLC0415

    from sqlalchemy import insert  # noqa: PLC0415

    from boardwatch.core.normalize import content_hash  # noqa: PLC0415
    from boardwatch.pipeline.liveness import engine_board_status  # noqa: PLC0415
    from boardwatch.store.db import ensure_schema, get_engine  # noqa: PLC0415
    from boardwatch.store.posting_blobs import insert_posting  # noqa: PLC0415
    from boardwatch.store.tables import (  # noqa: PLC0415
        board_scans,
        companies,
        jobs,
        runs,
    )

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    now = datetime(2026, 12, 14, tzinfo=UTC).replace(tzinfo=None)
    pid = "1340075857047"
    posting_row: int | None = None
    with engine.begin() as conn:
        for slug, status in (
            (NORTHROP_HOST, "closed"),
            (NORTHROP_HOST.upper(), "open"),
        ):
            company_id = int(
                conn.execute(
                    insert(companies).values(
                        name="Northrop Grumman", provider="eightfold", slug=slug,
                        source="registry", watched=True,
                    )
                ).inserted_primary_key[0]
            )
            job_id = int(
                conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0]
            )
            posting_row = insert_posting(
                conn, company_id=company_id, job_id=job_id, provider_posting_id=pid,
                title="Engineer", normalized_title="engineer",
                url=f"https://{slug}/careers/job/{pid}",
                first_seen_at=now, last_seen_at=now, status=status,
                content_hash=content_hash("x"), body_text="x",
            )
            run_id = int(
                conn.execute(insert(runs).values(started_at=now, status="ok"))
                .inserted_primary_key[0]
            )
            conn.execute(
                insert(board_scans).values(
                    run_id=run_id, company_id=company_id, started_at=now, finished_at=now,
                    status="complete", postings_listed=1, detail_deferred=0,
                    scan_kind="board",
                )
            )
    assert posting_row is not None
    _store_lookup_duplicate_slugs.engine = engine  # type: ignore[attr-defined]
    _store_lookup_duplicate_slugs.posting_id = posting_row  # type: ignore[attr-defined]
    return engine_board_status(engine)


@respx.mock
def test_case_variant_duplicate_board_postings_answer_unknown_not_a_pick(tmp_path: Path) -> None:
    """Fix round 2, item 1(a) (BLOCKER): two watched eightfold companies differing only by slug
    case, holding the same id closed+open. More than one matching board posting -> `unknown`
    (fail open; never pick one). Before the fix the lookup raised `MultipleResultsFound` out of
    the prober and `check_leads` aborted the run."""

    page = respx.get(NORTHROP_PAGE).mock(return_value=httpx.Response(200))
    lookup = _store_lookup_duplicate_slugs(tmp_path)
    prober = build_prober(_settings(tmp_path), board_status=lookup)

    # Directly: no crash, unknown, no network.
    result = prober(42, NORTHROP_PAGE)
    assert (result.verdict, result.signal) == ("unknown", "refetch_error")
    assert result.withholds is False
    assert not page.called

    # Through check_leads (the runner's unguarded path): the run survives and serves the lead.
    engine = _store_lookup_duplicate_slugs.engine  # type: ignore[attr-defined]
    posting_id = _store_lookup_duplicate_slugs.posting_id  # type: ignore[attr-defined]
    results = check_leads(engine, [posting_id], prober=prober)
    assert results[posting_id].verdict == "unknown"
    assert results[posting_id].withholds is False


@respx.mock
def test_a_lookup_that_raises_is_unknown_not_a_crash(tmp_path: Path) -> None:
    """Fix round 2, item 1(b) (BLOCKER): ANY exception from the board lookup (a DB fault such
    as "database is locked", a driver error) reads `unknown`/`refetch_error` with the fault in
    the detail, like every fetch fault — never out of the prober."""
    page = respx.get(NORTHROP_PAGE).mock(return_value=httpx.Response(200))

    def boom(host: str, ref: str) -> str | None:
        raise RuntimeError("database is locked")

    result = build_prober(_settings(tmp_path), board_status=boom)(42, NORTHROP_PAGE)

    assert (result.verdict, result.signal) == ("unknown", "refetch_error")
    assert result.withholds is False
    assert "RuntimeError" in result.detail
    assert "database is locked" in result.detail
    assert not page.called


@respx.mock
def test_without_a_lookup_the_board_page_keeps_todays_probe(tmp_path: Path) -> None:
    """CONTROL: no seam supplied (every existing caller shape) -> the page probe, unchanged."""
    page = respx.get(NORTHROP_PAGE).mock(
        return_value=httpx.Response(200, content=b"<html>no boot blob</html>")
    )

    result = build_prober(_settings(tmp_path))(42, NORTHROP_PAGE)

    assert page.called
    assert (result.verdict, result.signal) == ("alive", "refetch_ok")
# --- Ashby: the embedded job page (measured 2026-12-15) --------------------------------------

ASHBY_ID = "5c8201ff-6da7-47a1-a6d4-d698372ded00"
ASHBY_PAGE = f"https://jobs.ashbyhq.com/acme/{ASHBY_ID}"
ASHBY_EMBED = f"{ASHBY_PAGE}?embed=js"


def _ashby_page(*, job_id: str | None, careers: str | None, ad: str | None = None) -> str:
    """The parts of `window.__appData` the verdict reads, spelled as the live page spells them."""
    text = "" if ad is None else f',"descriptionHtml":{json.dumps(ad)}'
    posting = "null" if job_id is None else f'{{"id":"{job_id}","title":"Engineer"{text}}}'
    own = "null" if careers is None else f'"{careers}"'
    return (
        "<script>window.__appData = "
        f'{{"organization":{{"name":"Acme","customJobsPageUrl":{own}}},"posting":{posting}}};'
        "</script>"
    )


@pytest.mark.parametrize("url", [ASHBY_PAGE, f"{ASHBY_PAGE}/application?src=x", ASHBY_EMBED])
@respx.mock
def test_an_ashby_job_shown_only_on_the_employers_site_is_alive(tmp_path: Path, url: str) -> None:
    """The hosted page answers 404 for every job of such an employer, open ones included, so the
    page is never asked, and the lead gets the page that does open the job."""
    hosted = respx.get(ASHBY_PAGE, params={"embed": "js"}).mock(
        return_value=httpx.Response(
            200, text=_ashby_page(job_id=ASHBY_ID, careers="https://acme.example/careers")
        )
    )

    result = build_prober(_settings(tmp_path))(42, url)

    assert (result.verdict, result.signal, result.apply_url) == ("alive", "refetch_ok", ASHBY_EMBED)
    assert hosted.call_count == 1


@respx.mock
def test_an_ashby_job_with_a_hosted_page_keeps_its_own_link(tmp_path: Path) -> None:
    respx.get(ASHBY_EMBED).mock(
        return_value=httpx.Response(200, text=_ashby_page(job_id=ASHBY_ID, careers=None))
    )

    result = build_prober(_settings(tmp_path))(42, ASHBY_PAGE)

    assert (result.verdict, result.apply_url) == ("alive", None)


@respx.mock
def test_an_ashby_job_that_is_not_posted_is_gone(tmp_path: Path) -> None:
    respx.get(ASHBY_EMBED).mock(return_value=httpx.Response(404))

    result = build_prober(_settings(tmp_path))(42, ASHBY_PAGE)

    assert (result.verdict, result.signal) == ("dead", "refetch_gone")


@pytest.mark.parametrize("other", [None, "00000000-0000-4000-8000-000000000000"])
@respx.mock
def test_an_ashby_200_without_the_job_is_unknown(tmp_path: Path, other: str | None) -> None:
    """Ashby served a dead job an empty shell with a 200 in 2026-09 (T89). That is no evidence
    either way, and `alive` would clear a strike the job had earned."""
    respx.get(ASHBY_EMBED).mock(
        return_value=httpx.Response(200, text=_ashby_page(job_id=other, careers=None))
    )

    assert build_prober(_settings(tmp_path))(42, ASHBY_PAGE).verdict == "unknown"


@pytest.mark.parametrize(
    "url",
    [
        "https://jobs.ashbyhq.com/acme",
        "https://jobs.ashbyhq.com/acme/not-a-job-id",
        f"https://jobs.ashbyhq.com.example.test/acme/{ASHBY_ID}",
        f"https://acme.example/careers?ashby_jid={ASHBY_ID}",
    ],
)
@respx.mock
def test_any_other_ashby_shape_keeps_the_page_probe(tmp_path: Path, url: str) -> None:
    page = respx.get(url).mock(return_value=httpx.Response(404))

    assert build_prober(_settings(tmp_path))(42, url).verdict == "dead"
    assert page.called


@respx.mock
def test_a_linkedin_refusal_is_waited_out_and_the_job_is_answered(
    tmp_path: Path, waits: list[float]
) -> None:
    """T460. A 429 is the endpoint's answer to asking quickly; given up on, the closed job was
    served as `unknown`."""
    route = respx.get(LI_GUEST).mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(200, content=_li_body(closed=True)),
        ]
    )

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert route.call_count == 3
    assert (result.verdict, result.signal) == ("dead", "linkedin_closed")
    assert len(waits) >= 2 and all(seconds >= 2.9 for seconds in waits[-2:])


@respx.mock
def test_linkedin_leads_are_asked_three_seconds_apart(tmp_path: Path, waits: list[float]) -> None:
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=False)))
    probe = _li_prober(tmp_path)
    probe(41, LI_VIEW)
    waits.clear()

    probe(42, LI_VIEW)

    assert len(waits) == 1 and 2.5 < waits[0] <= 3.0


JOB_LD = {"@type": "JobPosting", "title": "Engineer", "description": "<p>Five years.</p>"}


def _ld_page(*postings: dict[str, object]) -> bytes:
    blocks = "".join(
        f'<script type="application/ld+json">{json.dumps(p)}</script>' for p in postings
    )
    return f"<html>{blocks}</html>".encode()


@respx.mock
def test_a_live_page_hands_back_its_own_job_text(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=_ld_page(JOB_LD)))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert result.verdict == "alive"
    assert result.ad_html == "<p>Five years.</p>"


@pytest.mark.parametrize(
    "content",
    [b"<html>no job data</html>", b"", _ld_page(JOB_LD, {**JOB_LD, "title": "Manager"})],
    ids=["none", "empty", "two-jobs"],
)
@respx.mock
def test_a_page_that_does_not_name_one_job_gives_no_text_and_stays_alive(
    tmp_path: Path, content: bytes
) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=content))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_the_text_of_a_page_the_url_redirects_to_is_not_this_jobs(tmp_path: Path) -> None:
    other = "https://boards.example.test/j/7"
    respx.get(URL).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(return_value=httpx.Response(200, content=_ld_page(JOB_LD)))

    result = build_prober(_settings(tmp_path))(42, URL)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_the_api_answers_hand_back_the_job_text_too(tmp_path: Path) -> None:
    info = {"title": "Engineer", "canApply": True, "jobDescription": "<p>Workday ad.</p>"}
    respx.get(WD_CXS).mock(return_value=httpx.Response(200, json={"jobPostingInfo": info}))
    respx.get(GREENHOUSE_API).mock(
        return_value=httpx.Response(
            200, json={"id": 8201469003, "title": "Engineer", "content": "&lt;p&gt;GH ad.&lt;/p&gt;"}
        )
    )
    respx.get(LI_GUEST).mock(
        return_value=httpx.Response(200, content=_li_body(closed=False, description="LinkedIn ad."))
    )
    probe = _li_prober(tmp_path)

    assert probe(1, WD_PAGE).ad_html == "<p>Workday ad.</p>"
    assert probe(2, GREENHOUSE_PAGE).ad_html == "<p>GH ad.</p>"
    assert "LinkedIn ad." in (probe(3, LI_VIEW).ad_html or "")


@respx.mock
def test_an_oracle_answer_hands_back_the_sections_the_board_scan_reads(tmp_path: Path) -> None:
    item = {
        "Id": ORA_ID,
        "Title": "Engineer",
        "CorporateDescriptionStr": "<p>About us.</p>",
        "ExternalDescriptionStr": "<p>Build it.</p>",
        "ExternalQualificationsStr": "<p>U.S. citizenship is required.</p>",
        "ExternalResponsibilitiesStr": None,
    }
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(200, json={"items": [item]}))

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert result.verdict == "alive"
    assert html_to_text(result.ad_html or "") == "Build it.\nU.S. citizenship is required."


@respx.mock
def test_the_text_an_oracle_answer_was_redirected_to_is_not_this_jobs(tmp_path: Path) -> None:
    other = "https://other.example/x"
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(
        return_value=httpx.Response(
            200, json={"items": [{"Id": ORA_ID, "ExternalDescriptionStr": "<p>x</p>"}]}
        )
    )

    assert build_prober(_settings(tmp_path))(42, ORA_PAGE).ad_html is None


@pytest.mark.parametrize("identity", [{"Id": f"{ORA_ID}9"}, {"Id": None}, {}])
@respx.mock
def test_an_oracle_answer_for_another_requisition_gives_no_text(
    tmp_path: Path, identity: dict[str, object]
) -> None:
    item = {**identity, "ExternalDescriptionStr": "<p>U.S. citizenship is required.</p>"}
    respx.get(ORA_DETAILS).mock(return_value=httpx.Response(200, json={"items": [item]}))

    result = build_prober(_settings(tmp_path))(42, ORA_PAGE)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_an_ashby_page_hands_back_the_text_of_the_job_asked_about(tmp_path: Path) -> None:
    ad = '<p>Say "hi"; 2 years.</p>'
    page = _ashby_page(job_id=ASHBY_ID, careers=None, ad=ad)
    respx.get(ASHBY_EMBED).mock(return_value=httpx.Response(200, text=page))

    result = build_prober(_settings(tmp_path))(42, ASHBY_PAGE)

    assert (result.verdict, result.ad_html) == ("alive", ad)


@respx.mock
def test_the_text_an_ashby_page_was_redirected_to_is_not_read(tmp_path: Path) -> None:
    other = "https://other.example/x"
    respx.get(ASHBY_EMBED).mock(return_value=httpx.Response(302, headers={"Location": other}))
    page = _ashby_page(job_id=ASHBY_ID, careers=None, ad="<p>Other text.</p>")
    respx.get(other).mock(return_value=httpx.Response(200, text=page))

    result = build_prober(_settings(tmp_path))(42, ASHBY_PAGE)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_an_ashby_page_without_a_text_is_still_alive(tmp_path: Path) -> None:
    page = _ashby_page(job_id=ASHBY_ID, careers=None)
    respx.get(ASHBY_EMBED).mock(return_value=httpx.Response(200, text=page))

    result = build_prober(_settings(tmp_path))(42, ASHBY_PAGE)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_a_dead_job_gives_no_text(tmp_path: Path) -> None:
    respx.get(LI_GUEST).mock(return_value=httpx.Response(200, content=_li_body(closed=True)))

    result = _li_prober(tmp_path)(42, LI_VIEW)

    assert (result.verdict, result.ad_html) == ("dead", None)


@respx.mock
def test_the_text_a_workday_answer_was_redirected_to_is_not_this_jobs(tmp_path: Path) -> None:
    other = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Other_R2"
    info = {"title": "Engineer", "canApply": True, "jobDescription": "<p>Another ad.</p>"}
    respx.get(WD_CXS).mock(return_value=httpx.Response(302, headers={"Location": other}))
    respx.get(other).mock(return_value=httpx.Response(200, json={"jobPostingInfo": info}))

    result = build_prober(_settings(tmp_path))(42, WD_PAGE)

    assert (result.verdict, result.ad_html) == ("alive", None)


@respx.mock
def test_a_night_linkedin_refuses_stops_waiting_until_it_answers(tmp_path: Path) -> None:
    refused = httpx.Response(429)
    route = respx.get(LI_GUEST).mock(return_value=refused)
    probe = _li_prober(tmp_path)

    asked = []
    for posting_id in range(5):
        before = route.call_count
        assert probe(posting_id, LI_VIEW).verdict == "unknown"
        asked.append(route.call_count - before)
    assert asked == [4, 4, 4, 1, 1]

    answer = httpx.Response(200, content=_li_body(closed=False))
    route.mock(side_effect=[answer, refused, answer])
    assert probe(5, LI_VIEW).verdict == "alive"
    assert probe(6, LI_VIEW).verdict == "alive"  # patient again: the refusal is waited out


# --- D-800: an ordinary careers page is read for its own answer ------------------------------

JOB_URL = "https://careers.example.test/jobs/12345-engineer"


def _ordinary(tmp_path: Path, html: str) -> Liveness:
    respx.get(JOB_URL).mock(return_value=httpx.Response(200, content=html.encode()))
    return build_prober(_settings(tmp_path))(42, JOB_URL)


def _page(line: str, extra: str = "") -> str:
    return f"<html><body><h1>Acme</h1><p>{line}</p>{extra}</body></html>"


@pytest.mark.parametrize(
    "line",
    [
        "Sorry, this position has been filled.",
        "This job is no longer available.",
        "THIS POSITION HAS BEEN CLOSED!",
        "This posting is not available",
        "This vacancy has now expired.",
        "Sorry, the job you're looking for is not available",
        "This job opportunity is no longer available.",
        "We are no longer accepting applications.",
        "Sorry, This Job is currently unavailable.",
        "Thank you for your interest.  We are currently not accepting any further applicants for this role.",
    ],
)
@respx.mock
def test_a_page_line_that_says_the_job_is_closed_is_DEAD(  # noqa: N802
    tmp_path: Path, line: str
) -> None:
    result = _ordinary(tmp_path, _page(line))

    assert (result.verdict, result.signal) == ("dead", "page_says_closed")


@pytest.mark.parametrize(
    "html",
    [
        _page(
            "This job is no longer available.",
            '<script type="application/ld+json">{"@type": "JobPosting"}</script>',
        ),
        _page("This job is no longer available.", "<script>var phApp = {};</script>"),
        _page("We are hiring.", "<script>\nThis job is no longer available.\n</script>"),
        _page("We accept applications until the position is filled."),
        _page("This role is not a remote job"),
        _page("This position is open until filled"),
    ],
    ids=["job-data", "phenom", "script-only", "until-filled", "not-remote", "open-until"],
)
@respx.mock
def test_a_page_that_does_not_say_the_job_is_closed_stays_ALIVE(  # noqa: N802
    tmp_path: Path, html: str
) -> None:
    result = _ordinary(tmp_path, html)

    assert (result.verdict, result.signal) == ("alive", "refetch_ok")


def _sent_to(tmp_path: Path, asked: str, final: str) -> Liveness:
    respx.get(url__eq=asked).mock(return_value=httpx.Response(302, headers={"Location": final}))
    landed = respx.get(url__eq=final).mock(
        return_value=httpx.Response(200, content=_page("Join Acme.").encode())
    )
    result = build_prober(_settings(tmp_path))(42, asked)
    assert landed.called
    return result


@pytest.mark.parametrize(
    "tail",
    [
        "/job-not-found/?jobid=1",
        "/Recruiting/Jobs/JobNotFound",
        "/jobs/position-not-available/",
        "/search?error=true",
        "/errorpage/?errortype=404",
        "/search?rr_message=job_not_found",
    ],
)
@respx.mock
def test_a_redirect_to_a_not_found_address_is_DEAD(tmp_path: Path, tail: str) -> None:  # noqa: N802
    result = _sent_to(tmp_path, JOB_URL, f"https://careers.example.test{tail}")

    assert (result.verdict, result.signal) == ("dead", "page_not_found_url")


@respx.mock
def test_a_redirect_to_an_exception_page_is_not_a_death(tmp_path: Path) -> None:
    result = _sent_to(
        tmp_path, JOB_URL, "https://careers.example.test/errorpage/?errortype=Exception"
    )

    assert result.verdict == "alive"


@pytest.mark.parametrize(
    ("asked", "final"),
    [
        (JOB_URL, "https://careers.example.test/jobs"),
        ("https://careers.example.test/postings/283889", "https://careers.example.test/postings"),
        (JOB_URL, "https://careers.example.test/"),
        ("https://www.example.test/jobs/12345", "https://example.test/jobs"),
    ],
)
@respx.mock
def test_a_redirect_up_to_the_list_of_jobs_is_DEAD(  # noqa: N802
    tmp_path: Path, asked: str, final: str
) -> None:
    result = _sent_to(tmp_path, asked, final)

    assert (result.verdict, result.signal) == ("dead", "page_sent_to_list")


@pytest.mark.parametrize(
    "final",
    [
        "https://careers.example.test/jobs?id=12345",
        "https://other.example.test/jobs",
        "https://careers.example.test/candidate/next",
    ],
    ids=["number-kept", "other-host", "not-a-parent"],
)
@respx.mock
def test_a_redirect_that_may_still_show_the_job_is_ALIVE(  # noqa: N802
    tmp_path: Path, final: str
) -> None:
    result = _sent_to(tmp_path, "https://careers.example.test/jobs/12345", final)

    assert result.verdict == "alive"


# --- D-800: hosts asked side by side ----------------------------------------------------------


def _answer(posting_id: int) -> Liveness:
    return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")


def test_two_hosts_are_in_flight_at_the_same_time() -> None:
    barrier = threading.Barrier(2, timeout=5)

    def prober(posting_id: int, url: str) -> Liveness:
        barrier.wait()  # raises BrokenBarrierError unless both are inside at once
        return _answer(posting_id)

    questions = [(1, "https://a.example.test/j/1"), (2, "https://b.example.test/j/2")]

    landed = list(ask_side_by_side(questions, prober, workers=2))

    assert sorted(posting_id for posting_id, *_ in landed) == [1, 2]


def test_one_hosts_pages_are_never_in_flight_together_and_keep_their_order() -> None:
    lock = threading.Lock()
    inside_a: list[int] = []
    second_of_a = threading.Event()
    overlaps: list[int] = []
    asked: list[int] = []

    def prober(posting_id: int, url: str) -> Liveness:
        if posting_id == 100:
            return _answer(posting_id)
        with lock:
            if inside_a:
                overlaps.append(posting_id)
                second_of_a.set()
            inside_a.append(posting_id)
            asked.append(posting_id)
        if posting_id == 1:
            # Stays in flight to give a second page of the same host every chance to start.
            second_of_a.wait(0.3)
        with lock:
            inside_a.remove(posting_id)
        return _answer(posting_id)

    a_pages = [(n, f"https://a.example.test/j/{n}") for n in range(1, 9)]
    a_pages[3] = (4, "https://A.Example.test/j/4")  # one host, however it is spelled

    landed = list(
        ask_side_by_side(
            [*a_pages, (100, "https://b.example.test/j/100")], prober, workers=4
        )
    )

    assert overlaps == []
    assert asked == list(range(1, 9))
    assert sorted(posting_id for posting_id, *_ in landed) == [*range(1, 9), 100]


def test_one_worker_yields_in_the_order_given() -> None:
    questions = [
        (3, "https://a.example.test/j/3"),
        (1, "https://b.example.test/j/1"),
        (2, "https://a.example.test/j/2"),
    ]

    landed = list(ask_side_by_side(questions, lambda pid, url: _answer(pid), workers=1))

    assert [(posting_id, url) for posting_id, url, *_ in landed] == questions


@pytest.mark.parametrize("workers", [1, 2])
def test_a_prober_that_raises_reaches_the_caller_and_earlier_answers_stand(workers: int) -> None:
    seen: list[int] = []

    def prober(posting_id: int, url: str) -> Liveness:
        if posting_id == 3:
            raise RuntimeError("boom")
        return _answer(posting_id)

    questions = [(n, f"https://a.example.test/j/{n}") for n in range(1, 6)]

    raised: list[BaseException] = []

    def consume() -> None:
        try:
            for posting_id, *_ in ask_side_by_side(questions, prober, workers=workers):
                seen.append(posting_id)
        except RuntimeError as exc:
            raised.append(exc)

    # A lost exception leaves the caller waiting for ever: fail here instead of hanging.
    caller = threading.Thread(target=consume, daemon=True)
    caller.start()
    caller.join(5)

    assert not caller.is_alive()
    assert [str(exc) for exc in raised] == ["boom"]
    assert seen == [1, 2]


def test_check_leads_asks_an_indeed_ad_by_its_key_and_never_opens_its_page(tmp_path: Path) -> None:
    """A new Indeed lead was delivered without an answer, because its page refuses this client."""
    from sqlalchemy import insert  # noqa: PLC0415

    from boardwatch.core.clock import utcnow  # noqa: PLC0415
    from boardwatch.core.liveness import Liveness  # noqa: PLC0415
    from boardwatch.pipeline.liveness import check_leads  # noqa: PLC0415
    from boardwatch.store import tables  # noqa: PLC0415
    from boardwatch.store.db import ensure_schema, get_engine  # noqa: PLC0415
    from boardwatch.store.posting_blobs import insert_posting  # noqa: PLC0415

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    gone, opened, page = "a" * 16, "b" * 16, "https://a.example.test/j/1"
    urls = [f"https://www.indeed.com/viewjob?jk={gone}", page,
            f"http://www.indeed.com/job/engineer-{opened}"]
    ids: list[int] = []
    with engine.begin() as conn:
        company = conn.execute(
            insert(tables.companies).values(
                name="Acme", provider="indeed", slug="acme", source="lane", watched=False
            )
        ).inserted_primary_key[0]
        for n, url in enumerate(urls):
            job = conn.execute(insert(tables.jobs).values(created_at=utcnow())).inserted_primary_key
            ids.append(int(insert_posting(
                conn, company_id=company, job_id=job[0], provider_posting_id=str(n),
                title="Engineer", normalized_title="engineer", url=url, locations_json=["Remote"],
                remote_policy="remote", first_seen_at=utcnow(), last_seen_at=utcnow(),
                status="open", consecutive_missing=0, content_hash="x", body_text="x",
            )))
    opened_pages: list[str] = []

    def prober(posting_id: int, url: str) -> Liveness:
        opened_pages.append(url)
        return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")

    asked: list[list[str]] = []

    def indeed(keys):  # type: ignore[no-untyped-def]
        asked.append(list(keys))
        return {gone: True, opened: False}

    answers = check_leads(engine, ids, prober=prober, indeed_prober=indeed)

    assert [(a.verdict, a.signal) for a in answers.values()] == [
        ("dead", "indeed_expired"), ("alive", "refetch_ok"), ("alive", "refetch_ok")
    ]
    assert asked == [[gone, opened]]
    assert opened_pages == [page]
    check_leads(engine, ids, prober=prober)
    assert len(opened_pages) == 4  # without the key check an ad is a page like any other



@pytest.mark.parametrize("workers", [1, 4])
def test_check_leads_answers_in_the_order_of_the_ids_given(tmp_path: Path, workers: int) -> None:
    from sqlalchemy import insert  # noqa: PLC0415

    from boardwatch.core.clock import utcnow  # noqa: PLC0415
    from boardwatch.store import tables  # noqa: PLC0415
    from boardwatch.store.db import ensure_schema, get_engine  # noqa: PLC0415
    from boardwatch.store.posting_blobs import insert_posting  # noqa: PLC0415

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    urls = [
        "https://a.example.test/j/1",
        None,
        "https://b.example.test/j/3",
        "https://a.example.test/j/4",
    ]
    ids: list[int] = []
    with engine.begin() as conn:
        company = conn.execute(
            insert(tables.companies).values(
                name="Acme", provider="jobapps", slug="acme", source="lane", watched=False
            )
        ).inserted_primary_key[0]
        for n, url in enumerate(urls):
            job = conn.execute(insert(tables.jobs).values(created_at=utcnow())).inserted_primary_key
            ids.append(
                int(
                    insert_posting(
                        conn, company_id=company, job_id=job[0], provider_posting_id=str(n),
                        title="Engineer", normalized_title="engineer", url=url,
                        locations_json=["Remote"], remote_policy="remote",
                        first_seen_at=utcnow(), last_seen_at=utcnow(), status="open",
                        consecutive_missing=0, content_hash=f"h{n}", body_text="Body",
                    )
                )
            )
    given = ids[::-1]

    results = check_leads(engine, given, prober=lambda pid, url: _answer(pid), workers=workers)

    assert list(results) == given
    assert results[ids[1]].signal == "no_url"
    assert [results[i].signal for i in (ids[0], ids[2], ids[3])] == ["refetch_ok"] * 3


@pytest.mark.parametrize("workers", [1, 4])
def test_a_url_that_does_not_parse_is_still_asked_side_by_side(workers: int) -> None:
    """Every question is answered exactly once. The production prober answers such a URL
    `unknown` itself, so grouping the questions by host must not raise on it."""
    questions = [(1, "https://[broken/j/1"), (2, "https://a.example.test/j/2")]

    landed = list(ask_side_by_side(questions, lambda pid, url: _answer(pid), workers=workers))

    assert sorted(posting_id for posting_id, *_ in landed) == [1, 2]


# --- the cases a review found that would have closed an open job (D-800) -------------------------


@pytest.mark.parametrize("sentence", [
    "This position is not open to candidates requiring sponsorship.",
    "This position is no longer open to relocation candidates.",
    "This role is closed to external applicants.",
    "This position is filled through an agency.",
    "This position is not accepting applications from third-party recruiters.",
    "This job is no longer accepting applications from agencies.",
    "This role is not currently accepting applications through recruiters.",
    "This position is not accepting applications at this time from agencies.",
    "We are no longer accepting applications by email.",
    "This role is not open-ended.",
    "This job is not accepting applications and has been removed.",
    "We are no longer accepting applications, resumes or calls from recruiters.",
    "We are no longer accepting applications or resumes by mail.",
    "This position is not accepting applications, inquiries, or resumes from agencies.",
    "This position is not accepting applications at this time, from agencies.",
    "This position is not accepting applications please apply through our website.",
    "This role is not available, however, to residents of Colorado.",
    "This role is not available or suitable for remote work.",
    "This position is not accepting applications<br>from third-party recruiters.",
    "This role is closed<br>to external applicants.",
    "We are currently not accepting any further applicants for this role from agencies.",
])
def test_a_statement_about_who_may_apply_is_no_closed_job(sentence: str) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    page = f"<h1>Engineer</h1><p>{sentence}</p>".encode()
    assert verdict_for_job_page(1, page, URL, URL).verdict == "alive"


@pytest.mark.parametrize("sentence", [
    "This job is no longer accepting applications.",
    "We are no longer accepting applications",
    "This position is not accepting applications at this time.",
    "This position is no longer available anymore.",
    "This position is closed - thank you for your interest.",
    "This position has been filled, but we have other openings.",
    "This job is no longer available and has been removed.",
    "This job is closed or no longer available.",
    "This job is no longer available, please see our other jobs.",
    "This position has been filled<br>See our other jobs",
])
def test_a_closed_statement_that_ends_there_is_a_closed_job(sentence: str) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    page = f"<h1>Engineer</h1><p>{sentence}</p>".encode()
    result = verdict_for_job_page(1, page, URL, URL)
    assert (result.verdict, result.signal) == ("dead", "page_says_closed")


def _moved(asked: str, final: str) -> Liveness:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    host = "https://acme.example.test"
    return verdict_for_job_page(1, b"x", host + asked, host + final)


_UUID = "8be4bd8c-4153-4e59-b886-8495d2240f2e"


@pytest.mark.parametrize(("asked", "final"), [
    ("/jobs/123", "/jobs?id=123"),
    ("/jobs/12345", "/jobs?id=0012345"),
    ("/jobs/0012345", "/jobs?id=12345"),
    ("/jobs/12345/software-engineer", "/jobs/12345"),
    ("/jobs/12345/new-grad-2027", "/jobs/12345"),
    ("/careers/software-engineer/apply", "/careers/software-engineer"),
    ("/careers/software-engineer", "/careers?job=software-engineer"),
    ("/careers/software-engineer", "/careers#software-engineer"),
    (f"/postings/{_UUID}", f"/postings?open={_UUID}"),
    ("/careers/404?source=indeed", "/careers/404"),
    ("/careers/404", "/careers/404/"),
    ("/jobs/software%20engineer", "/jobs?q=software%20engineer"),
    ("/careers/software-engineer", "/careers?job=Software+Engineer"),
    ("/careers/software-engineer", "/careers?gh_jid=4567"),
    ("/careers/-/software-engineer", "/careers?role=software_engineer"),
])
def test_an_address_that_may_still_be_the_job_is_alive(asked: str, final: str) -> None:
    assert _moved(asked, final).verdict == "alive"


@pytest.mark.parametrize(("asked", "final", "signal"), [
    ("/jobs/123", "/jobs?page=1", "page_sent_to_list"),
    ("/jobs/12345", "/jobs?page=1", "page_sent_to_list"),
    ("/careers/software-engineer", "/careers", "page_sent_to_list"),
    (f"/en/postings/{_UUID}", "/", "page_sent_to_list"),
    ("/en-us/jobs/12345", "/en-us", "page_sent_to_list"),
    ("/about/open-positions/12345", "/about/open-positions", "page_sent_to_list"),
    ("/jobs/12345/software-engineer", "/jobs/", "page_sent_to_list"),
    ("/careers/-/12345", "/careers?page=2", "page_sent_to_list"),
    ("/careers/software-engineer", "/careers?page=12", "page_sent_to_list"),
    ("/careers/715", "/404", "page_not_found_url"),
    ("/careers/715", "/careers/job-not-found/", "page_not_found_url"),
])
def test_an_address_that_shows_the_job_is_gone_is_dead(
    asked: str, final: str, signal: str
) -> None:
    result = _moved(asked, final)
    assert (result.verdict, result.signal) == ("dead", signal)


def test_an_ad_indeed_names_without_a_status_is_unknown_and_never_gone() -> None:
    from boardwatch.lanes.indeed import parse_status  # noqa: PLC0415
    from boardwatch.pipeline.liveness import indeed_answers  # noqa: PLC0415

    opened, silent, dropped = "a" * 16, "b" * 16, "c" * 16
    content = json.dumps({"data": {"jobData": {"results": [
        {"job": {"key": opened, "expired": False}}, {"job": {"key": silent, "expired": None}},
    ]}}}).encode()
    pages = [(n, f"https://www.indeed.com/viewjob?jk={key}")
             for n, key in enumerate((opened, silent, dropped))]

    answers = indeed_answers(pages, lambda _keys: parse_status(content))

    assert [answers[n].verdict for n in range(3)] == ["alive", "unknown", "dead"]


def test_the_shortlist_asks_indeed_at_most_twice() -> None:
    from boardwatch.pipeline.death_probe import INDEED_STATUS_REQUESTS  # noqa: PLC0415
    from boardwatch.pipeline.liveness import INDEED_SHORTLIST_REQUESTS  # noqa: PLC0415

    assert INDEED_STATUS_REQUESTS + INDEED_SHORTLIST_REQUESTS == 15  # what the owner approved



_UKG_MESSAGE = '<h3 data-i18n="Opportunity.OpportunityError.OpportunityUnavailableMessage"></h3>'
_UKG_FLAG = (
    '<script>new US.Opportunity.CandidateOpportunityDetail({{"Id":1,"OpportunityIsClosed":{}}});'
    "</script>"
)
_UKG_DATA = "<script>new US.Opportunity.CandidateOpportunityDetail({\"Id\": 1});</script>"


@pytest.mark.parametrize(("html", "expected"), [
    (_UKG_MESSAGE, ("dead", "page_says_closed")),
    (_UKG_DATA, ("alive", "refetch_ok")),
    (_UKG_MESSAGE + _UKG_DATA, ("alive", "refetch_ok")),
    (_UKG_FLAG.format("true"), ("dead", "page_says_closed")),
    (_UKG_FLAG.format("false"), ("alive", "refetch_ok")),
], ids=["closed", "open", "both", "flag-closed", "flag-open"])
@respx.mock
def test_a_ukg_page_is_closed_when_it_carries_the_message_and_no_job(
    tmp_path: Path, html: str, expected: tuple[str, str]
) -> None:
    result = _ordinary(tmp_path, f"<html><body>{html}</body></html>")

    assert (result.verdict, result.signal) == expected


# T553: what ten dead leads and open jobs of the same sites answered on 2026-12-26.
_PS = "https://hr.example.test/psc/c/HRS_HRAM_FL.GBL?Page={}&SiteId=54000&JobOpeningId={}"
_FRONT_PAGE_DATA = (
    '<script type="application/ld+json">{"@context": "https://schema.org/", '
    '"@type" : "JobPosting", "title" : "Best Job Opening in USA"}</script>'
)


@pytest.mark.parametrize(("asked", "final", "html", "signal"), [
    ("https://careers.viva-it.com/careers/opportunities/job-detail/net-developer-AVILNS12",
     "https://careers.viva-it.com/", _FRONT_PAGE_DATA, "page_sent_to_list"),
    ("https://corporate.target.com/job/id/R0000475221",
     "https://corporate.target.com/careers", "", "page_sent_to_list"),
    ("https://careers.acaglobal.com/job/Durham-Software-Developer-NC/1429154",
     "https://careers.acaglobal.com/errorpage/?errortype=Exception", "", "page_sent_to_list"),
    (_PS.format("HRS_APP_JBPST_FL", 305776), _PS.format("HRS_APP_SCHJOB_FL", ""), "",
     "page_sent_to_list"),
    ("https://careers.pageuppeople.com/782/cw/en/job/525282",
     "https://careers.pageuppeople.com/782/cw/en-us/listing/?jobnotfound=true", "",
     "page_not_found_url"),
    ("https://careers.google.com/jobs/results/99532-software-engineer/",
     "https://www.google.com/about/careers/applications/jobs/results/99532-software-engineer/",
     '<h2 class="r4nke">Job not found.</h2>', "page_says_closed"),
], ids=["viva", "target", "aca", "peoplesoft", "pageup", "google"])
def test_a_site_that_shows_its_page_for_a_gone_job_is_dead(
    asked: str, final: str, html: str, signal: str
) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    result = verdict_for_job_page(1, html.encode(), asked, final)
    assert (result.verdict, result.signal) == ("dead", signal)


@pytest.mark.parametrize(("asked", "final", "html"), [
    # The iCIMS outage: these jobs are open.
    ("https://careers.garmin.com/jobs/18572?lang=en-us",
     "https://www.garmin.com/en-US/careers/job-listings/", ""),
    ("https://jobs.constellationenergy.com/jobs/146021",
     "https://www.constellationenergy.com/site-update.html", ""),
    # Open jobs of the sites above.
    ("https://corporate.target.com/job/id/R0000482124",
     "https://corporate.target.com/jobs/w21/24/sr-engineer", ""),
    ("https://careers.viva-it.com/careers/opportunities/job-detail/mail-processor-SMAZMP152",
     "https://careers.viva-it.com/careers/opportunities/job-detail/mail-processor-SMAZMP152", ""),
    (_PS.format("HRS_APP_JBPST_FL", 306915), _PS.format("HRS_APP_JBPST_FL", 306915) + "&x=1", ""),
    # A lead whose own address is the list or the search page was not sent there.
    ("https://corporate.target.com/careers", "https://corporate.target.com/careers/", ""),
    (_PS.format("HRS_APP_SCHJOB_FL", ""), _PS.format("HRS_APP_SCHJOB_FL", "") + "&x=1", ""),
    # Another host's front page with job data, and Google's words on another site.
    ("https://careers.example.test/job-detail/engineer-1", "https://careers.example.test/",
     _FRONT_PAGE_DATA),
    ("https://careers.example.test/jobs/1", "https://careers.example.test/jobs/1",
     "<h2>Job not found.</h2>"),
], ids=["garmin", "constellation", "target", "viva", "peoplesoft", "list-itself", "search-itself",
        "other-front-page", "other-site-words"])
def test_an_answer_that_only_looks_like_a_gone_job_is_alive(
    asked: str, final: str, html: str
) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    assert verdict_for_job_page(1, html.encode(), asked, final).verdict == "alive"


@pytest.mark.parametrize(("title", "verdict"), [("", "dead"), (".NET Developer", "alive")])
def test_job_data_without_a_title_is_no_job(title: str, verdict: str) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    page = (
        '<script type="application/ld+json">{"@context" : "http://schema.org/",\r\n\t'
        f'"@type" : "JobPosting",\r\n\t"title" : "{title}"}}</script><p>Thank you for your '
        "interest in a position with CGI. This posting has now closed.</p>"
    ).encode()
    assert verdict_for_job_page(1, page, URL, URL).verdict == verdict


# T555: what two dead leads and open jobs of the same sites answered on 2026-12-26.
_LINK = "https://linkmfg.hireclick.com"
_LINK_LIST = "<title>\r\n\tDiscover a Career with Link Manufacturing, Ltd.\r\n</title>"
_LINK_LEAD = "/jb/application-developer/view/272025?utm_source=Indeed&utm_content=Feed"
_COALITION = "https://app.testedrecruits.com"
_COALITION_LIST = (
    '<div id="iframeFromTestedRecruits" data-company-id="1" '
    'data-company-name="coalition-technologies">'
)


@pytest.mark.parametrize(("asked", "final", "html"), [
    (_LINK + _LINK_LEAD, f"{_LINK}/jobboard/", _LINK_LIST),
    (f"{_LINK}/jb/application-developer/view/999999", f"{_LINK}/jobboard/", _LINK_LIST),
    (f"{_COALITION}/posting/16787", f"{_COALITION}/jobsListings/1/coalition-technologies",
     _COALITION_LIST),
], ids=["link-lead", "link-made-up", "coalition-lead"])
def test_a_job_sent_to_its_sites_own_list_is_dead(asked: str, final: str, html: str) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    result = verdict_for_job_page(1, html.encode(), asked, final)
    assert (result.verdict, result.signal) == ("dead", "page_sent_to_list")


@pytest.mark.parametrize(("asked", "final"), [
    (f"{_LINK}/jb/manufacturing-engineer/view/259676",
     f"{_LINK}/jb/manufacturing-engineer/view/259676"),
    (f"{_COALITION}/posting/16886", f"{_COALITION}/posting/16886"),
    # The same moves on a host nobody measured.
    ("https://careers.example.test" + _LINK_LEAD, "https://careers.example.test/jobboard/"),
    ("https://careers.example.test/posting/16787",
     "https://careers.example.test/jobsListings/1/coalition-technologies"),
], ids=["link-open", "coalition-open", "link-other-host", "coalition-other-host"])
def test_an_open_job_or_another_sites_list_is_alive(asked: str, final: str) -> None:
    from boardwatch.core.liveness import verdict_for_job_page  # noqa: PLC0415

    assert verdict_for_job_page(1, b"", asked, final).verdict == "alive"


_FLATIRON = "https://flatiron.com/careers/open-positions/job?gh_jid={}"
_FLATIRON_API = "https://boards-api.greenhouse.io/v1/boards/flatironhealth/jobs/{}"
_GH_GONE = b'{"status":404,"error":"Job not found"}'


@pytest.mark.parametrize(("job_id", "status", "body", "want"), [
    (8123090, 404, _GH_GONE, ("dead", "greenhouse_unposted")),
    (8429475, 200, b'{"id":8429475,"title":"Associate Research Scientist"}',
     ("alive", "refetch_ok")),
], ids=["gone", "open"])
@respx.mock
def test_a_flatiron_job_page_is_asked_of_its_greenhouse_board(
    tmp_path: Path, job_id: int, status: int, body: bytes, want: tuple[str, str]
) -> None:
    """The site's page answers 200 for a gone job, so it must not be what decides."""
    page = respx.get(url__startswith="https://flatiron.com/").mock(
        return_value=httpx.Response(200)
    )
    respx.get(_FLATIRON_API.format(job_id)).mock(
        return_value=httpx.Response(status, content=body)
    )

    result = build_prober(_settings(tmp_path))(42, _FLATIRON.format(job_id))

    assert not page.called
    assert (result.verdict, result.signal) == want


@pytest.mark.parametrize("url", [
    "https://careers.example.test/careers/open-positions/job?gh_jid=8123090",
    "https://flatiron.com/careers/open-positions?gh_jid=8123090",
    "https://flatiron.com/careers/open-positions/job?gh_jid=abc",
])
@respx.mock
def test_any_other_gh_jid_page_keeps_the_page_probe(tmp_path: Path, url: str) -> None:
    api = respx.get(url__startswith="https://boards-api.greenhouse.io/")
    page = respx.get(url).mock(return_value=httpx.Response(200))

    assert build_prober(_settings(tmp_path))(42, url).verdict == "alive"
    assert page.called and not api.called
