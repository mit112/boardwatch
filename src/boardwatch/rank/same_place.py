"""Whether two postings name the same place, read off the location strings they carry."""

from __future__ import annotations

import re
from functools import lru_cache

from boardwatch.core.normalize import canonical_location
from boardwatch.rank.location_data import (
    NON_US_COUNTRIES,
    POLICY_ONLY,
    US_COUNTRY_SEGMENTS,
    US_STATE_ABBREVS,
    US_STATE_NAME_TO_ABBREV,
    US_STATE_NAMES,
)

_NON_ALNUM = re.compile(r"[^a-z0-9]")
_WS = re.compile(r"\s+")
_REMOTE = re.compile(r"\bremote\b")
_NOT_A_CITY = US_COUNTRY_SEGMENTS | US_STATE_ABBREVS | {"remote", ""}

# Every mark ends a name, but a space, a dot, an apostrophe and a hyphen between two letters.
_MARKS = re.compile(r"(?:[^\w\s.'\u2019-]|[\d_]|(?<![^\W\d_])-|-(?![^\W\d_]))+")
_SILENT = re.compile(r"[.'\u2019]")
# What a name for a city with its surroundings adds to the city's own: "Greater Houston".
_AROUND = re.compile(r"^greater | (?:bay |metro |metropolitan )?area$")
_NEW_YORK = frozenset({"new york city", "nyc"})
_STATES = US_STATE_NAME_TO_ABBREV | {"puerto rico": "pr"}
_ABBREVS = frozenset(_STATES.values())
_CODES = _ABBREVS | US_COUNTRY_SEGMENTS
# "Irving Texas United States", with no mark between the city and its state.
_UNMARKED = re.compile(
    rf"(.+?) ({'|'.join([*_STATES, *_ABBREVS])})(?: (?:us|usa|united states))?"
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
        pattern = re.compile(rf"\b{re.escape(_words(city))}\b")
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


def _pieces(location: str) -> list[str]:
    """The string cut into names. A hyphen between letters is part of a name ("Winston-Salem"),
    unless a code stands beside one: "US-MA-ANDOVER-AN1 ~ 350 Lowell St". With no space at all,
    "US-FL-Miami-Beach" may write one as a hyphen, so all that is no code is one name."""
    found: list[str] = []
    for segment in _SILENT.sub("", location.lower()).split(","):
        for piece in _MARKS.split(segment):
            parts = [part.strip() for part in piece.split("-")]
            whole = " ".join(" ".join(parts).split())
            if whole in POLICY_ONLY or _CODES.isdisjoint(parts):
                parts = [whole]
            elif " " not in segment.strip():
                codes = [part for part in parts if part in _CODES]
                parts = [*codes, " ".join(part for part in parts if part not in _CODES)]
            found += [_AROUND.sub("", part) for part in parts]
    return found


@lru_cache(maxsize=65_536)
def _read(location: str) -> tuple[frozenset[str], frozenset[str]]:
    """The whole names in one location string, and the states it gives, or else the countries.

    A state's name written out is the state, not a city, except the first of two: "New York, New
    York" is the city. A country counts only where no state does: "Lebanon, PA" is a city, and
    "United States & Canada" is every state."""
    pieces = _pieces(location)
    regions = _ABBREVS.intersection(pieces)
    names = [piece for piece in pieces if piece not in _CODES and piece not in POLICY_ONLY]
    if not regions and (spelled := [name for name in names if name in _STATES]):
        city = names[:1] if len(spelled) > 1 and names[0] == spelled[0] else []
        regions = frozenset(_STATES[name] for name in spelled[len(city) :])
        names = city + [name for name in names if name not in _STATES]
    if not regions:
        marks = [_UNMARKED.fullmatch(name) for name in names]
        regions = frozenset(_STATES.get(mark[2], mark[2]) for mark in marks if mark)
        names = [mark[1] if mark else name for mark, name in zip(marks, names, strict=True)]
    if not regions and US_COUNTRY_SEGMENTS.isdisjoint(pieces):
        regions = NON_US_COUNTRIES.intersection(names)
        names = [name for name in names if name not in regions]
    names = ["new york" if name in _NEW_YORK else name for name in names]
    return frozenset(names) - POLICY_ONLY, regions


def same_city(a: object, b: object) -> bool:
    """Whether the two name one city by its WHOLE name: "Miami" is not "Miami Lakes".

    All the names in one location string must be in the other ("HQ - New York City" holds more than
    "New York, NY"), and their states must not differ. A word this does not know makes another
    place, and that is the safe side: an ad shown twice costs a glance, a job held as another's copy
    is never seen. `shares_city` finds a city inside longer names, and only the D-689 rule, which
    asks for the employer and the title too, reads it.
    """
    return any(
        here and there and (here <= there or there <= here) and _agree(ours, theirs)
        for here, ours in map(_read, _strings(a))
        for there, theirs in map(_read, _strings(b))
    )


def may_be_same_place(a: object, b: object) -> bool:
    """The two name one city; or one of them names none, and their states do not differ."""
    left, right = [_read(item) for item in _strings(a)], [_read(item) for item in _strings(b)]
    if any(names for names, _ in left) and any(names for names, _ in right):
        return same_city(a, b)
    ours, theirs = (
        frozenset(region for _, regions in side for region in regions) for side in (left, right)
    )
    return _agree(ours, theirs)


def _agree(ours: frozenset[str], theirs: frozenset[str]) -> bool:
    return not ours or not theirs or not ours.isdisjoint(theirs)
