"""The runner's side of `LanePreference`: which ads a lane should open first, by the rules that will
judge them later (T546, D-829).

No rule lives here. A top employer is the job tiers' own (D-826), an entry-level title is the tiers'
own, and what the ranker turns down is the listing gate's (D-663). So an ad that goes to the front
is one that can turn gold, and an ad that goes to the back is one that no list would show.
"""

from __future__ import annotations

from typing import Any

from boardwatch.core.settings import Settings
from boardwatch.lanes.base import LanePreference
from boardwatch.rank.heuristic import profile_view_from_row
from boardwatch.rank.job_tiers import load_employer_lists, read_employer, says_entry
from boardwatch.rank.listing_gate import build_listing_gate
from boardwatch.rank.role_taxonomy import load_role_taxonomy
from boardwatch.rank.sponsors import SPONSORS_FILENAME, load_sponsor_index
from boardwatch.rank.title_band import load_entry_tier


def lane_preference(profile_row: Any, settings: Settings) -> tuple[LanePreference, list[str]]:
    """The preference for this run, and what is wrong with the files behind it.

    Never raises: this only orders additive work, and a broken file costs the order it would have
    given. A file that is there and cannot be read is a problem to report. One that is not there is
    not, because neither the employer list nor the visa filings are required.
    """
    config_dir = settings.config_dir
    lists = load_employer_lists(config_dir)
    index = load_sponsor_index(config_dir)
    problems = [f"lane order: {lists.problem}"] if lists.problem is not None else []
    if index.problem is not None and (config_dir / SPONSORS_FILENAME).exists():
        problems.append(f"lane order: {index.problem}")

    def top_employer(name: str) -> bool:
        return read_employer(name, index, lists).top

    if profile_row is None:
        return LanePreference(top_employer=top_employer), problems
    try:
        # None for a profile that does not look for entry-level jobs: then no title goes first.
        tier = load_entry_tier(config_dir, profile_row)
        gate = build_listing_gate(
            profile_view_from_row(profile_row, tier),
            load_role_taxonomy(config_dir),
            settings.location_filter_mode,
        )
    except Exception as exc:  # noqa: BLE001 - additive breadth never fails the run
        problems.append(f"lane order: {type(exc).__name__}: {exc}")
        return LanePreference(top_employer=top_employer), problems
    return (
        LanePreference(
            top_employer=top_employer,
            entry_title=lambda title: tier is not None and says_entry(title, "", tier),
            turned_down=gate,
        ),
        problems,
    )
