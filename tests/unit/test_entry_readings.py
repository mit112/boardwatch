"""T576: the page keeps what `says_entry` and `asks_for_a_year` said of an ad. A kept reading never
speaks for another tier, title or body. Each pair below is (`says_entry`, `asks_for_a_year`).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from boardwatch.delivery import api
from boardwatch.rank.leveling import FieldTier, field_tier, load_leveling

TAKES = "We ask for 0 to 2 years of experience."
ASKS = "1+ years of professional software experience"


@pytest.fixture()
def tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FieldTier:
    monkeypatch.setattr(api, "_ENTRY_READINGS", None)
    found = field_tier(load_leveling(tmp_path), "software")
    assert found is not None
    return found


def test_another_tier_reads_the_same_ad_again(tier: FieldTier) -> None:
    vetoed = replace(tier, entry_marker_vetoes=(*tier.entry_marker_vetoes, "new grad"))
    ad = ("Software Engineer, New Grad", ASKS)
    assert api._entry_reader(tier)(*ad) == (True, False)
    assert api._entry_reader(vetoed)(*ad) == (False, True)
    assert api._entry_reader(tier)(*ad) == (True, False)


def test_a_changed_body_is_read_again(tier: FieldTier) -> None:
    assert api._entry_reader(tier)("Software Engineer", TAKES) == (True, False)
    assert api._entry_reader(tier)("Software Engineer", ASKS) == (False, True)


def test_a_changed_title_is_read_again(tier: FieldTier) -> None:
    assert api._entry_reader(tier)("Software Engineer", TAKES) == (True, False)
    assert api._entry_reader(tier)("Software Engineer II", TAKES) == (False, False)
