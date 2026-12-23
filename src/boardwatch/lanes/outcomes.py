"""The closed catalog of JD-acquisition outcomes (design §4.4).

Every outcome is a distinct typed value with its own counter, recorded at the site that knows
which one applies. The specification for this is the prior art's failure mode inverted: job-apps'
`fetch_rendered_jd` wraps everything in `except Exception: return ""`, so a missing browser
dependency, a timeout and a login wall are one empty string. Its browser tier then ran 11
consecutive scheduled runs recovering exactly zero, and nothing failed.

`is_silent_outage` exists so that condition is reportable. A tier that attempted work and resolved
nothing is not a benign zero.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, get_args

AcquisitionOutcome = Literal[
    # A body arrived with the listing itself, at no extra request.
    "body_inline",
    # A body arrived from a second request against a resolvable posting URL.
    "body_fetched",
    # 401 / 403. The host knows who we are and said no.
    "fetch_refused",
    # 404 / 410. The posting is gone; that is not a fetch defect.
    "fetch_gone",
    # Timeout, 5xx, transport error. Retryable in principle, absent in fact.
    "fetch_unavailable",
    # A dependency the tier needs is not installed. NEVER folded into a fetch failure — that
    # exact confusion is what hid the prior art's outage for 11 days.
    "dependency_missing",
    # A response arrived and extraction produced nothing substantive.
    "extracted_empty",
    # The two-sided login-wall test fired (design §4.5): >=2 wall markers AND zero real-JD
    # section markers. One-sided fails — nearly every real posting says "Sign in" in a footer.
    "rejected_login_wall",
    # Extracted, but below the quality floor, or the body declared a different role family.
    "rejected_quality_gate",
    # Seen, but no acquisition was attempted for it. Three ways to get here: no resolvable
    # posting reference existed; the per-run body budget was already spent; or it duplicates a
    # posting this run already took. Widened from "no resolvable posting URL" when the first
    # aggregator lane shipped and hit the other two -- deliberately, rather than inventing an
    # outcome per cause, because what a reader needs from this bucket is that the posting was
    # seen and NOT fetched. Counted, never skipped silently: that is the whole point.
    "not_attemptable",
    # A GROUP directory link whose target is gone (T220): the job-apps staging root links
    # groups, and the refresher's link-refresh race leaves one dangling. Counted once per GROUP,
    # because the records behind it are unknowable. Not folded into `not_attemptable`, which
    # counts records the lane saw and rejected; these records were never seen at all. Kept out
    # of `attempted` (`_GROUP_UNIT`).
    "dangling_group_link",
    # A GROUP directory that is there but cannot be read (T238): its stat, its listing, or the
    # stat of one of its entries raises for a reason other than absence -- a permission or I/O
    # error. Counted once per GROUP for `dangling_group_link`'s reason -- the records behind it
    # are unknowable -- and a partly readable group still yields its readable records. Not
    # folded into `dangling_group_link`, because its target is there: a broken link wants the
    # refresher, an unreadable group wants its permissions. Kept out of `attempted`
    # (`_GROUP_UNIT`).
    "unreadable_group",
]

ACQUISITION_OUTCOMES: tuple[str, ...] = get_args(AcquisitionOutcome)

# Why a posting was counted `not_attemptable`, for a lane that tells the causes apart (T492). One
# number for all of them hid a source that had stopped naming its boards behind ordinary skips.
SkipCause = Literal[
    # The listing carries nothing this repo can key a company and a posting on.
    "no_identity",
    "no_title",
    # A posting this run already took, seen again under another search.
    "duplicate",
    # Keyed, but on a board no provider here can read a body from.
    "no_readable_board",
    # The lane's request budget for the run was already spent.
    "budget_spent",
]

SKIP_CAUSES: tuple[str, ...] = get_args(SkipCause)

# The only two outcomes that produced a usable body. Named rather than derived by exclusion, so
# that adding an outcome cannot silently make it count as a success.
_RESOLVED: frozenset[str] = frozenset({"body_inline", "body_fetched"})

# Outcomes counted per source GROUP, not per record, and so left out of `attempted`: that is a
# record count, published as the funnel's `lanes[].attempted`.
_GROUP_UNIT: frozenset[str] = frozenset({"dangling_group_link", "unreadable_group"})


class UnknownAcquisitionOutcome(ValueError):
    """Raised at the recording site for an outcome outside the closed catalog."""

    def __init__(self, name: str) -> None:
        super().__init__(f"unknown acquisition outcome: {name!r}")
        self.name = name


class AcquisitionTally:
    """Counts every acquisition attempt by outcome, with all twelve keys always present.

    All twelve are instrumented, so a 0 here is a measured zero rather than an absence. That
    distinction is the whole point: an absent key reads as "not measured", and D-022/D-023 record
    a naive attribution of exactly that kind as nearly having cost job-apps a working adapter.
    """

    def __init__(self) -> None:
        self._counts: dict[str, int] = dict.fromkeys(ACQUISITION_OUTCOMES, 0)
        self._skipped: dict[str, int] = {}

    def record(self, outcome: str) -> None:
        if outcome not in self._counts:
            raise UnknownAcquisitionOutcome(outcome)
        self._counts[outcome] += 1

    def skip(self, cause: SkipCause) -> None:
        """Record one `not_attemptable`, and why."""
        if cause not in SKIP_CAUSES:
            raise UnknownAcquisitionOutcome(cause)
        self.record("not_attemptable")
        self._skipped = self._skipped or dict.fromkeys(SKIP_CAUSES, 0)
        self._skipped[cause] += 1

    @property
    def counts(self) -> Mapping[str, int]:
        return dict(self._counts)

    @property
    def skipped(self) -> Mapping[str, int]:
        """`not_attemptable` by cause, every cause present. Empty when nothing was recorded through
        `skip`: the lane skipped nothing, or does not tell its causes apart."""
        return dict(self._skipped)

    @property
    def attempted(self) -> int:
        return sum(count for name, count in self._counts.items() if name not in _GROUP_UNIT)

    @property
    def resolved(self) -> int:
        return sum(count for name, count in self._counts.items() if name in _RESOLVED)

    @property
    def is_silent_outage(self) -> bool:
        """Attempts were made and none produced a body.

        Not `resolved == 0` alone: a tier with nothing to do is not an outage, and reporting one
        would train the reader to ignore the signal.

        `not_attemptable` is EXCLUDED from the attempt side, because that is what its name says:
        the item was seen and deliberately not requested. Counting it made the predicate
        contradict this docstring, and the effect was not theoretical -- 152 of the 160 hits in
        the recorded hiring.cafe mix sit on an ATS with no body-inlined board, so a run that
        resolved nothing simply because nothing reachable turned up printed SILENT OUTAGE while
        being perfectly healthy. That is the cry-wolf this predicate exists to avoid.

        It does not weaken the signal for the other lanes, but the REASON is not the one this
        docstring gave until 2026-09-01. It said `not_attemptable` in the other lanes "means the
        request budget was spent". **That is only one of its three causes in `lanes/linkedin.py`,
        and measurably the rarest.** The other two fire in `_group_by_company`, which runs BEFORE
        the budget loop: an `UnparseableCard`, and a posting already seen UNDER ANOTHER FACET --
        and `software engineer` and `backend engineer` overlap by design, so the second is the
        bulk. Run 139 measured it: 682 cards seen, 520 counted `not_attemptable`, **162 surviving
        grouping against a budget of 300**, so `remaining <= 0` never fired at all.

        Left uncorrected this would point a reader at the wrong knob -- raising
        `lane_posting_budget` to recover those 520, when the lane never reaches the budget it has.
        The predicate itself is unaffected: every one of the three causes is "seen and not
        requested", which is exactly what must be excluded from the attempt side.

        `dangling_group_link` never reaches this subtraction (T220): it counts groups, not
        records, so `attempted` already leaves it out (`_GROUP_UNIT`). A run that found only
        broken links attempted nothing and is not an outage; a broken link beside a failed fetch
        does not mask the failure. The next run re-reads the link once the refresher finishes.
        `unreadable_group` (T238) is the same unit and is left out the same way.
        """
        return self.attempted - self._counts["not_attemptable"] > 0 and self.resolved == 0
