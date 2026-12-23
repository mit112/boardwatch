"""Whether two postings name the same place, read off the location strings they carry."""

from __future__ import annotations

import re

from boardwatch.core.normalize import canonical_location
from boardwatch.rank.location_data import US_COUNTRY_SEGMENTS, US_STATE_ABBREVS, US_STATE_NAMES

_NON_ALNUM = re.compile(r"[^a-z0-9]")
_WS = re.compile(r"\s+")
_REMOTE = re.compile(r"\bremote\b")
_NOT_A_CITY = US_COUNTRY_SEGMENTS | US_STATE_ABBREVS | {"remote", ""}


# A city inside a longer name is another city: "Kansas City" is not "North Kansas City", "York" is
# not "New York", and "Palm Beach" is not "Palm Beach Gardens".
_NOT_AFTER = "".join(
    rf"(?<!\b{word} )" for word in (
        "north", "south", "east", "west", "new", "old", "upper", "lower", "fort", "port", "lake",
        "mount", "saint", "st", "san", "santa", "el", "los", "las", "little", "grand",
    )
)
_NOT_BEFORE = (
    r"(?! (?:park|gardens|beach|heights|hills|springs|falls|village|valley|grove|shores|harbor)\b)"
)


def _segments(location: str) -> list[str]:
    return [segment.strip() for segment in canonical_location(location).split(",")]


def _words(text: str) -> str:
    return _WS.sub(" ", _NON_ALNUM.sub(" ", text.lower())).strip()


def _strings(locations: object) -> list[str]:
    if not isinstance(locations, list):
        return []
    return [item for item in locations if isinstance(item, str)]


def shares_city(lane_locations: object, board_locations: object) -> bool:
    """Whether a city the lane posting names is one the board posting names.

    The lane side is read strictly: a location's first segment is its city, unless it is a
    country, a state, or a bare name that is also a state ("New York", "Washington"). The board
    side is read loosely, because boards write a place as "US,TX,Austin", "San Jose (CA)" or
    "HQ - New York City": the city must occur as whole words in a segment that is not itself a
    state or a country ("Seattle, Washington" canonicalizes to "seattle, wa", so "Washington,
    DC" is not found in it). A board location that names a different state is another place
    ("Columbus, OH" / "Columbus, GA").
    """
    board = [_segments(item) for item in _strings(board_locations)]
    for item in _strings(lane_locations):
        segments = _segments(item)
        city = segments[0]
        if city in _NOT_A_CITY or (len(segments) == 1 and city in US_STATE_NAMES):
            continue
        state = segments[1] if len(segments) > 1 and segments[1] in US_STATE_ABBREVS else None
        pattern = re.compile(rf"{_NOT_AFTER}\b{re.escape(_words(city))}\b{_NOT_BEFORE}")
        if not _words(city):
            continue
        for other in board:
            other_state = other[1] if len(other) > 1 and other[1] in US_STATE_ABBREVS else None
            if state is not None and other_state is not None and state != other_state:
                continue
            if any(
                pattern.search(_words(segment)) for segment in other if segment not in _NOT_A_CITY
            ):
                return True
    return False


def is_remote(remote_policy: str, locations: object) -> bool:
    if remote_policy == "remote":
        return True
    return isinstance(locations, list) and any(
        isinstance(item, str) and _REMOTE.search(item.lower()) for item in locations
    )


def names_a_city(locations: object) -> bool:
    """Whether any location names a city, and not only a state, a country or "Remote". Boards also
    write the city last ("US,TX,Austin")."""
    for item in _strings(locations):
        first, *rest = _segments(item)
        if first not in _NOT_A_CITY and (rest or first not in US_STATE_NAMES):
            return True
        if any(part not in _NOT_A_CITY and part not in US_STATE_NAMES for part in rest):
            return True
    return False


def may_be_same_place(a: object, b: object) -> bool:
    """The two share a city, or one of them does not name one."""
    if not names_a_city(a) or not names_a_city(b):
        return True
    return shares_city(a, b) or shares_city(b, a)
