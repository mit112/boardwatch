"""T402: an offset-carrying `posted_at` must behave exactly like its naive-UTC twin.

Every expected value below is derived from the ticket's acceptance sentence, BEFORE running
the code: 2026-12-01T07:00:00-05:00 IS 2026-12-01T12:00:00 UTC, so with NOW pinned at
2026-12-04T12:00:00 the posting is exactly 3 days old — recency = 2**(-3/14), the why line
reads "3d", and a stats window whose cutoff lands on the same instant includes it while one
landing a second later excludes it. Naive inputs are the control: they must be unchanged.
No provider writes an offset date today (TICKETS-2026-09-22c.md T402), but a legacy/manual
row can carry one, and the read sites must not raise TypeError on it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from boardwatch.core.settings import RankWeights
from boardwatch.rank.explain import why_summary
from boardwatch.rank.heuristic import (
    GENERIC_TITLE_TOKENS,
    ProfileView,
    Score,
    recency,
    score_posting,
)
from boardwatch.reports.stats import PostingStat, summarize

NOW = datetime(2026, 12, 4, 12, 0, 0)
NAIVE = datetime(2026, 12, 1, 12, 0, 0)  # exactly 3 days before NOW
AWARE_MINUS5 = datetime(2026, 12, 1, 7, 0, tzinfo=timezone(timedelta(hours=-5)))
AWARE_PLUS14 = datetime(2026, 12, 2, 2, 0, tzinfo=timezone(timedelta(hours=14)))
AWARE_UTC = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HALF_LIFE = 14.0
# 2 ** (-3 / 14): exp decay at exactly 3 days with a 14-day half-life.
EXPECTED_RECENCY = 2 ** (-3 / HALF_LIFE)


def _profile() -> ProfileView:
    return ProfileView(
        skills=frozenset({"Python"}),
        target_titles=("Backend Engineer",),
        exclude_titles=(),
        locations=(),
        remote_only=False,
    )


def _score(posted_at: datetime | None) -> float:
    return score_posting(
        _profile(), {"Python"}, "Backend Engineer", posted_at, [], "remote",
        RankWeights(), NOW, HALF_LIFE, generic_title_tokens=GENERIC_TITLE_TOKENS,
    ).total


def _stat(posted_at: datetime | None) -> PostingStat:
    return PostingStat(posting_id=1, posted_at=posted_at, passes_filters=True, verdict="eligible")


class TestRecencyAware:
    """rank/heuristic.recency: the site every ranker (top/show/notify/delivery) funnels through."""

    def test_naive_is_unchanged_control(self) -> None:
        assert recency(NAIVE, NOW, HALF_LIFE) == pytest.approx(EXPECTED_RECENCY)

    def test_offset_minus_five_matches_naive_twin(self) -> None:
        assert recency(AWARE_MINUS5, NOW, HALF_LIFE) == pytest.approx(EXPECTED_RECENCY)

    def test_offset_plus_fourteen_matches_naive_twin(self) -> None:
        assert recency(AWARE_PLUS14, NOW, HALF_LIFE) == pytest.approx(EXPECTED_RECENCY)

    def test_aware_utc_matches_naive_twin(self) -> None:
        assert recency(AWARE_UTC, NOW, HALF_LIFE) == pytest.approx(EXPECTED_RECENCY)

    def test_missing_is_still_undefined(self) -> None:
        assert recency(None, NOW, HALF_LIFE) is None

    def test_score_posting_total_matches_naive_twin(self) -> None:
        # Same total as the naive twin AND the spec value, so the two cannot agree by accident.
        naive_total = _score(NAIVE)
        assert naive_total == pytest.approx(_score(AWARE_MINUS5))
        recency_comp = score_posting(
            _profile(), {"Python"}, "Backend Engineer", AWARE_MINUS5, [], "remote",
            RankWeights(), NOW, HALF_LIFE, generic_title_tokens=GENERIC_TITLE_TOKENS,
        ).components["recency"].value
        assert recency_comp == pytest.approx(EXPECTED_RECENCY)
        assert naive_total > 0.0  # guard: a scorer frozen at 0 would pass the equality above


class TestWhySummaryAware:
    """rank/explain.why_summary: the age text top/delivery render. Same instant, same text."""

    def _score_obj(self) -> Score:
        return score_posting(
            _profile(), {"Python"}, "Backend Engineer", NAIVE, [], "remote",
            RankWeights(), NOW, HALF_LIFE, generic_title_tokens=GENERIC_TITLE_TOKENS,
        )

    def test_naive_unchanged_control(self) -> None:
        assert why_summary(self._score_obj(), NAIVE, NOW) == "covers 1/1 skills · title · 3d"

    def test_offset_matches_naive_text(self) -> None:
        assert why_summary(self._score_obj(), AWARE_MINUS5, NOW) == "covers 1/1 skills · title · 3d"

    def test_offset_plus_fourteen_matches_naive_text(self) -> None:
        assert why_summary(self._score_obj(), AWARE_PLUS14, NOW) == "covers 1/1 skills · title · 3d"

    def test_aware_utc_matches_naive_text(self) -> None:
        assert why_summary(self._score_obj(), AWARE_UTC, NOW) == "covers 1/1 skills · title · 3d"


class TestStatsCutoffAware:
    """reports/stats.summarize cutoff compare. NOW - 7d == 2026-11-27T12:00:00 naive."""

    def test_exact_boundary_aware_is_included(self) -> None:
        # 07:00 at -05:00 IS the cutoff instant; the window is inclusive (>=).
        aware_boundary = datetime(2026, 11, 27, 7, 0, tzinfo=timezone(timedelta(hours=-5)))
        r = summarize([_stat(aware_boundary)], now=NOW, window_days=7, seen=1, tracked=0)
        assert r.qualified == 1

    def test_one_second_before_cutoff_aware_is_excluded(self) -> None:
        aware_before = datetime(
            2026, 11, 27, 6, 59, 59, tzinfo=timezone(timedelta(hours=-5))
        )
        r = summarize([_stat(aware_before)], now=NOW, window_days=7, seen=1, tracked=0)
        assert r.qualified == 0

    def test_one_second_after_cutoff_aware_is_included(self) -> None:
        aware_after = datetime(
            2026, 11, 27, 7, 0, 1, tzinfo=timezone(timedelta(hours=-5))
        )
        r = summarize([_stat(aware_after)], now=NOW, window_days=7, seen=1, tracked=0)
        assert r.qualified == 1

    def test_naive_boundary_control(self) -> None:
        r = summarize(
            [_stat(datetime(2026, 11, 27, 12, 0, 0))], now=NOW, window_days=7, seen=1, tracked=0
        )
        assert r.qualified == 1

    def test_aware_utc_boundary_matches_naive(self) -> None:
        r = summarize(
            [_stat(datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC))],
            now=NOW, window_days=7, seen=1, tracked=0,
        )
        assert r.qualified == 1
