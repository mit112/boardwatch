"""P6 item 6 — the liveness decision itself, with no network and no store.

The claim under test is one-directional and is the whole design: **only an explicit gone-status
withholds a lead.** Every other outcome is served. These cases are the boundary of that claim,
written so that widening `GONE_STATUSES` — the single most tempting change here — turns one red.
"""

from __future__ import annotations

import pytest

from boardwatch.core.liveness import (
    GONE_STATUSES,
    SIGNAL_VERDICTS,
    SIGNALS,
    VERDICTS,
    ContradictoryLiveness,
    Liveness,
    UnknownLivenessVerdict,
    verdict_for_adp_requisition,
    verdict_for_apple_detail,
    verdict_for_board_status,
    verdict_for_eightfold_position,
    verdict_for_failure,
    verdict_for_greenhouse_job,
    verdict_for_indeed_status,
    verdict_for_job_page,
    verdict_for_linkedin_guest,
    verdict_for_marked_page,
    verdict_for_moved_page,
    verdict_for_oracle_details,
    verdict_for_smartrecruiters_posting,
    verdict_for_status,
    verdict_for_workday_cxs,
    verdict_without_url,
)


@pytest.mark.parametrize("status", [404, 410])
def test_a_gone_status_withholds_the_lead(status: int) -> None:
    result = verdict_for_status(7, status)
    assert result.verdict == "dead"
    assert result.signal == "refetch_gone"
    assert result.withholds is True


@pytest.mark.parametrize("status", [200, 301, 302, 401, 403, 429, 500, 502, 503])
def test_every_other_status_is_served(status: int) -> None:
    """403 is the one that matters most and is measured, not hypothetical: on 2026-08-10
    `pinterestcareers.com` answered 403 to an unfamiliar user agent for a live posting. Reading
    403 as gone would blacklist whole employers silently."""
    assert verdict_for_status(7, status).withholds is False


def test_a_gone_status_arriving_as_a_FAILURE_still_withholds() -> None:  # noqa: N802
    """The path that actually runs. `Fetcher._send_once` raises `FetchFailure` for EVERY
    non-200, so in production a 404 never reaches `verdict_for_status` — reading only the happy
    path would make the probe find nothing at all while every test still passed."""
    result = verdict_for_failure(7, 404, "HTTP 404 for https://x.test/j/1")
    assert result.verdict == "dead"
    assert result.signal == "refetch_gone"
    # The URL survives: withholding a lead is the one outcome somebody will check by hand.
    assert result.detail == "HTTP 404 for https://x.test/j/1"


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (None, "ConnectTimeout: timed out"),
        (None, "ConnectError: refused"),
        (403, "HTTP 403 for https://x.test/j/1"),
        (500, "HTTP 500 for https://x.test/j/1"),
    ],
)
def test_an_unknown_outcome_fails_OPEN(status: int | None, detail: str) -> None:  # noqa: N802
    """Fail-open is the direction chosen per gate (CLAUDE.md): the cost of serving a dead
    posting is one wasted résumé; the cost of withholding a live one is a job nobody ever
    sees and nobody can know was missed."""
    result = verdict_for_failure(7, status, detail)
    assert result.verdict == "unknown"
    assert result.withholds is False
    assert result.detail == detail  # the reason survives, so a run can be diagnosed


def test_a_posting_with_no_url_claims_nothing() -> None:
    """`postings.url` is nullable. Nothing was asked, so nothing is asserted."""
    result = verdict_without_url(7)
    assert result.verdict == "unknown"
    assert result.signal == "no_url"
    assert result.withholds is False


def test_a_gone_status_reached_THROUGH_A_REDIRECT_is_served() -> None:  # noqa: N802
    """The stored URL never answered gone — something it was sent to did. An employer migrating
    ATS whose old links point at a new host with a dead deep-link path would otherwise have every
    one of its live requisitions withheld, and the 404 in the message would look conclusive."""
    result = verdict_for_failure(
        7, 404, "HTTP 404 for https://new.example/careers", redirected=True
    )
    assert result.verdict == "unknown"
    assert result.signal == "refetch_gone_after_redirect"
    assert result.withholds is False


def test_a_redirect_is_only_forgiven_for_the_GONE_statuses() -> None:  # noqa: N802
    """A redirected 403 is already `unknown`; it must keep the transport-error signal rather than
    claim a gone-status was seen. The new signal means one thing or it means nothing."""
    assert verdict_for_failure(7, 403, "HTTP 403", redirected=True).signal == "refetch_error"


def test_the_catalogs_are_closed_and_pinned() -> None:
    """Turning any other status into a withholding one has to edit a test that says why it is
    not one. Same for inventing a verdict outside the catalog."""
    assert GONE_STATUSES == frozenset({404, 410})
    assert VERDICTS == ("alive", "dead", "unknown")
    assert set(SIGNALS) == {
        "refetch_gone",
        "workday_unposted",
        "oracle_unposted",
        "linkedin_closed",
        "linkedin_not_accepting",
        "smartrecruiters_inactive",
        "eightfold_unposted",
        "adp_unposted",
        "page_marked_closed",
        "apple_unposted",
        "greenhouse_unposted",
        "board_closed",
        "page_gone_after_redirect",
        "page_not_found_url",
        "page_says_closed",
        "page_sent_to_list",
        "indeed_expired",
        "refetch_gone_after_redirect",
        "refetch_ok",
        "refetch_error",
        "no_url",
    }
    # Every signal declares its verdict, and `dead` is reachable through exactly seventeen of them:
    # a 404/410 from the URL asked about, Workday's CXS 403 naming S22, an Oracle HCM detail
    # resource answering an empty `items`, LinkedIn's guest top card marked
    # closed or (D-842) with an empty place for the Apply button, and (D-684)
    # SmartRecruiters' `active: false`, Eightfold's `Position not found` and ADP's empty requisition,
    # (D-751) a measured careers host's own page marked closed, (D-753) an Apple detail page
    # whose data holds no `jobDetails`, Greenhouse's job resource answering `Job not found`, and a
    # watched board's stored row closed for the posting the URL names (`board_closed`), and (D-800)
    # an ordinary careers page's own answer (a gone-status reached by redirect, a not-found
    # address, a closed statement, a redirect up to the list) and Indeed's `expired`.
    assert set(SIGNAL_VERDICTS) == set(SIGNALS)
    assert [s for s, v in SIGNAL_VERDICTS.items() if v == "dead"] == [
        "refetch_gone",
        "workday_unposted",
        "oracle_unposted",
        "linkedin_closed",
        "linkedin_not_accepting",
        "smartrecruiters_inactive",
        "eightfold_unposted",
        "adp_unposted",
        "page_marked_closed",
        "apple_unposted",
        "greenhouse_unposted",
        "board_closed",
        "page_gone_after_redirect",
        "page_not_found_url",
        "page_says_closed",
        "page_sent_to_list",
        "indeed_expired",
    ]


# The Apply button's place in the guest top card, byte for byte as LinkedIn served it on 2026-12-28:
# job 1424025, which its employer's own board had closed on 2026-12-11, and job 1502314, open.
_CTA = '<div class="top-card-layout__cta-container flex flex-wrap mt-0.5 papabear:mt-0 ml-[-12px]">'
NOT_ACCEPTING = f"{_CTA} <!----> <!----> </div>"
ACCEPTING = (
    f'{_CTA} <button class="apply-button apply-button--default top-card-layout__cta mt-2 ml-1.5 '
    'h-auto babybear:flex-auto top-card-layout__cta--primary btn-md btn-primary" '
    'data-tracking-control-name="public_jobs_apply-link-onsite">Apply</button> <!----> </div>'
)


def _top_card(cta: str, *, title: str = "top-card-layout__title", after: str = "") -> bytes:
    return (
        f'<section class="top-card-layout"><h2 class="{title}">Engineer</h2>{cta}</section>'
        f'<div class="show-more-less-html"><p>The job.</p>{after}</div>'
    ).encode()


def test_a_linkedin_card_with_an_empty_place_for_the_button_is_DEAD() -> None:  # noqa: N802
    """T566: "Not currently accepting applications", which the guest page never says in words."""
    result = verdict_for_linkedin_guest(7, 200, _top_card(NOT_ACCEPTING))
    assert (result.verdict, result.signal) == ("dead", "linkedin_not_accepting")
    assert result.withholds is True


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_top_card(ACCEPTING), id="a button"),
        pytest.param(_top_card(""), id="no such element"),
        pytest.param(_top_card(NOT_ACCEPTING.replace("cta-container", "actions")), id="renamed"),
        pytest.param(_top_card(NOT_ACCEPTING.replace("cta-container", "cta-container-x")),
                     id="a longer class name"),
        pytest.param(_top_card(f"{_CTA} Apply on the site </div>"), id="text in it"),
        pytest.param(_top_card(f"{_CTA} <!-- <x> --> <a href='#'>Apply</a></div>"), id="a link in it"),
        pytest.param(_top_card(ACCEPTING, after=NOT_ACCEPTING), id="only in the description"),
    ],
)
def test_any_other_linkedin_card_stays_ALIVE(body: bytes) -> None:  # noqa: N802
    """The empty element is the evidence, not a missing button: a redesign must not close leads."""
    assert verdict_for_linkedin_guest(7, 200, body).verdict == "alive"


def test_an_empty_place_for_the_button_says_nothing_without_a_job_or_after_a_redirect() -> None:
    no_title = verdict_for_linkedin_guest(7, 200, _top_card(NOT_ACCEPTING, title="other"))
    moved = verdict_for_linkedin_guest(7, 200, _top_card(NOT_ACCEPTING), redirected=True)
    assert (no_title.verdict, moved.verdict) == ("unknown", "unknown")
    assert moved.signal == "refetch_gone_after_redirect"


def test_a_card_full_of_comments_is_read_in_linear_time() -> None:
    """Comments that could be split in more than one way made such a pattern exponential."""
    body = _top_card(f"{_CTA}{'<!---->' * 5000}<b>x</b></div>")
    assert verdict_for_linkedin_guest(7, 200, body).verdict == "alive"


def test_every_signal_in_the_catalog_is_actually_emitted() -> None:
    """A catalog entry nothing produces is a bucket that cannot be audited. `not_probed` was in
    this catalog and was emitted by nothing — an unprobed run reports `checked is None` instead."""
    emitted = {
        verdict_for_status(1, 200).signal,
        verdict_for_status(1, 404).signal,
        verdict_for_failure(1, None, "x").signal,
        verdict_for_failure(1, 404, "x", redirected=True).signal,
        verdict_without_url(1).signal,
        verdict_for_workday_cxs(1, 403, b'{"errorCode":"S22"}').signal,
        verdict_for_oracle_details(1, 200, b'{"items":[]}').signal,
        verdict_for_linkedin_guest(
            1, 200, b'<figcaption class="closed-job__flavor--closed"></figcaption>'
        ).signal,
        verdict_for_linkedin_guest(1, 200, _top_card(NOT_ACCEPTING)).signal,
        verdict_for_smartrecruiters_posting(
            1, 200, b'{"id": "9", "active": false}', posting_ref="9"
        ).signal,
        verdict_for_eightfold_position(
            1, 404, b'{"status": 404, "error": {"message": "Position not found"}}', position_id="9"
        ).signal,
        verdict_for_adp_requisition(
            1, 200, b'{"postingInstructions":[],"links":[],"organizationalUnits":[],'
            b'"requisitionLocations":[],"screeningRequirements":[],"sponsoredVisaTypeCodes":[]}'
        ).signal,
        verdict_for_marked_page(
            1, 200, b"", "https://jobs.saic.com/jobs/1-x",
            "https://jobs.saic.com/?job_not_found=true", host="jobs.saic.com",
        ).signal,
        verdict_for_apple_detail(1, 200, {"root": {}}, redirected=False).signal,
        verdict_for_greenhouse_job(
            1, 404, b'{"status":404,"error":"Job not found"}', job_id="9"
        ).signal,
        verdict_for_board_status(1, "closed", "jobs.example.test", "9").signal,
        verdict_for_moved_page(verdict_for_failure(1, 404, "x", redirected=True)).signal,
        verdict_for_job_page(
            1, b"", "https://a.example.test/jobs/1", "https://a.example.test/job-not-found/"
        ).signal,
        verdict_for_job_page(
            1, b"<p>This job is no longer available.</p>", "https://a.example.test/j/1", ""
        ).signal,
        verdict_for_job_page(
            1, b"", "https://a.example.test/jobs/1", "https://a.example.test/jobs"
        ).signal,
        verdict_for_indeed_status(1, True).signal,
    }
    assert emitted == set(SIGNALS)


def test_a_board_row_closed_is_DEAD_and_open_or_anything_else_is_unknown() -> None:  # noqa: N802
    """T382: the watched board closed this posting — `dead`. Open is NOT `alive` (the listing is
    not a fresh sighting, so it must not clear strikes), and a value outside the stored catalog
    says nothing either."""
    closed = verdict_for_board_status(7, "closed", "jobs.example.test", "123")
    assert (closed.verdict, closed.signal) == ("dead", "board_closed")
    assert closed.withholds is True
    for status in ("open", "pending", ""):
        result = verdict_for_board_status(7, status, "jobs.example.test", "123")
        assert result.verdict == "unknown"
        assert result.withholds is False


def test_an_out_of_catalog_verdict_raises_and_names_the_VERDICT() -> None:  # noqa: N802
    """Typed at the raise site, so no caller downstream classifies a liveness outcome by
    string-matching a message (CLAUDE.md). The exception says WHICH field was wrong."""
    with pytest.raises(UnknownLivenessVerdict) as exc:
        Liveness(posting_id=1, verdict="gone", signal="refetch_ok")
    assert exc.value.verdict == "gone"
    assert exc.value.signal is None


def test_an_out_of_catalog_signal_raises_and_names_the_SIGNAL() -> None:  # noqa: N802
    """Asserted separately from the verdict case, because one exception class serving both is
    exactly how a traceback ends up saying "not a verdict" about a bad signal."""
    with pytest.raises(UnknownLivenessVerdict) as exc:
        Liveness(posting_id=1, verdict="alive", signal="body_says_closed")
    assert exc.value.signal == "body_says_closed"
    assert exc.value.verdict is None


def test_a_verdict_its_signal_does_not_sanction_cannot_be_BUILT() -> None:  # noqa: N802
    """Both fields catalogued and still wrong. `dead` + `refetch_error` is the dangerous pair: it
    passes both membership checks and withholds a posting that merely timed out, inverting the
    fail-open direction at a call site rather than in the catalog where it could be reviewed."""
    with pytest.raises(ContradictoryLiveness) as exc:
        Liveness(posting_id=1, verdict="dead", signal="refetch_error")
    assert exc.value.expected == "unknown"
    assert exc.value.signal == "refetch_error"


def test_only_dead_withholds() -> None:
    """The whole gate, in one assertion: `alive` and `unknown` both reach the lead list. Built
    through the signal catalog, since a verdict no signal carries can no longer be constructed."""
    withholding = {
        verdict
        for signal, verdict in SIGNAL_VERDICTS.items()
        if Liveness(posting_id=1, verdict=verdict, signal=signal).withholds
    }
    assert withholding == {"dead"}


@pytest.mark.parametrize(("expired", "verdict"), [(True, "dead"), (None, "dead"), (False, "alive")])
def test_indeeds_answer_about_an_ad(expired: bool | None, verdict: str) -> None:
    """D-800: `expired`, or an ad left out of an answer that names others, is dead."""
    assert verdict_for_indeed_status(7, expired).verdict == verdict


def test_only_a_moved_gone_status_is_turned_into_a_death() -> None:
    """A redirected 404 on a page is a death; an ordinary failure is returned as it was."""
    moved = verdict_for_failure(7, 410, "HTTP 410", redirected=True)
    assert verdict_for_moved_page(moved).signal == "page_gone_after_redirect"
    assert verdict_for_moved_page(moved).verdict == "dead"
    refused = verdict_for_failure(7, 403, "HTTP 403", redirected=True)
    assert verdict_for_moved_page(refused) == refused
