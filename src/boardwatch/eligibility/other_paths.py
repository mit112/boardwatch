"""A years bar the posting states that is not THIS person's bar (T474).

Two shapes, both structural, and both read only for a bar that would otherwise reject:

  a second route   "Bachelor's degree and 3 years of experience; or Master's degree and 1 year".
                   The routes are joined by an explicit OR, on one line or across lines, and each
                   states a degree AND its own duration. A bar is waived only by ANOTHER route
                   whose degree and duration the profile meets. A degree in a separate sentence
                   with no OR waives nothing, and neither does one with no duration (D-449).
  a level ladder   "Level 1: 0-2 years ... Level 2: 2+ years ...". A bar inside a HIGHER rung than
                   the lowest one the posting describes is that rung's. The lowest rung's own bars
                   always stand.

Either answer is `unknown`, never `met`: a route's degree field and skill are not compared here.
The words that name a degree and a level label are the catalog's (`route_degrees`,
`ladder_label`); this module holds only the structure.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass

from boardwatch.eligibility.detect import (
    _COUNT_WORDS,
    _SECTION_BREAK,
    _looks_like_header,
)

_LINK = r"(?:or|alternatively)(?!\w)"
_LINK_LEAD = re.compile(rf"[\s•‣●\-*(]*{_LINK}", re.IGNORECASE)
_LINK_TAIL = re.compile(r"(?<!\w)or\W*\Z", re.IGNORECASE)
# Between an OR and the degree or count it opens a route with: a few words of the same phrase. A
# coordinator, a comma or a sentence end there means the OR joined something else ("1 year of
# Python or Java and 5+ years", "Python or Java, a Bachelor's degree").
_LINK_GAP = re.compile(
    r"[\s,:]*(?:alternatively[\s,:]*)?(?:in\s+lieu\s+of\s+[^,;]{0,30},)?"
    r"(?:(?!(?<!\w)(?:and|with|plus|or)(?!\w)|(?<=[a-z]{2})[.!?]\s)[^;,]){0,60}\Z",
    re.IGNORECASE,
)
# How many OR-linked lines on each side of a bar are read. Real lists hold two to five routes; the
# bound keeps a body of nothing but such lines from costing its square.
_MAX_LINKED = 8
_DURATION = re.compile(
    rf"(?<![\w.,$])(?P<count>\d{{1,2}}|{'|'.join(_COUNT_WORDS)})(?:\s*\(\s*(?P<digits>\d{{1,2}})\s*\))?"
    r"\s*\+?\s*(?:(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?(?:or\s+more\s+)?"
    r"(?:(?P<months>months?)|years?|yrs?)(?!\w)"
    r"|(?<!\w)no\s+(?:(?:prior|previous|work|professional|additional)\s+)*experience(?!\w)",
    re.IGNORECASE,
)
_PAY = re.compile(r"[$€£]")
# A bar for everyone, wherever it stands: the last rung does not own it.
_EVERYONE = re.compile(
    r"(?<!\w)(?:(?:all|every|each|any|both)\s+(?:applicants?|candidates?|levels?|positions?)"
    r"|regardless\s+of\s+level)(?!\w)",
    re.IGNORECASE,
)
_LIST_HEADING = re.compile(r"(?<!\w)(?:qualifications?|requirements?)(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class Route:
    """One alternative: the lowest degree it names and the longest duration it asks for."""

    start: int
    end: int
    rank: int | None
    years: float | None


def _durations(text: str) -> list[tuple[int, float]]:
    found: list[tuple[int, float]] = []
    for match in _DURATION.finditer(text):
        count = match["digits"] or match["count"]
        if count is None:
            found.append((match.start(), 0.0))
            continue
        years = float(count) if count.isdigit() else _COUNT_WORDS.index(count.lower()) + 1.0
        found.append((match.start(), years / 12 if match["months"] else years))
    return found


def _routes(text: str, degrees: Mapping[int, re.Pattern[str]]) -> list[Route]:
    """`text` cut at each OR that opens a new route: one after a piece that already states a
    duration, and straight before a degree or a count. So "a Bachelor's or Master's degree and 3
    years" is one route, and "3 years; or a Master's degree and 1 year" is two."""
    durations = _durations(text)
    named = [(m.start(), rank) for rank, rx in degrees.items() for m in rx.finditer(text)]
    opens = sorted({at for at, _ in durations} | {at for at, _ in named})
    cuts = [0]
    for link in re.finditer(rf"(?<!\w){_LINK}", text, re.IGNORECASE):
        if not any(cuts[-1] <= at < link.start() for at, _ in durations):
            continue
        head = bisect_right(opens, link.end())
        if head < len(opens) and _LINK_GAP.match(text[link.end() : opens[head]]):
            cuts.append(link.start())
    routes: list[Route] = []
    for start, end in zip(cuts, [*cuts[1:], len(text)], strict=True):
        ranks = [rank for at, rank in named if start <= at < end]
        years = [value for at, value in durations if start <= at < end]
        routes.append(Route(start, end, min(ranks, default=None), max(years, default=None)))
    return routes


def second_route(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    degrees: Mapping[int, re.Pattern[str]],
    total_years: int,
) -> tuple[int, str] | None:
    """The cheapest OTHER route beside the bar at `span` whose duration `total_years` meets, as
    (the degree rank it asks for, its text), or None. The caller compares the degree."""
    here = bisect_right([offset for offset, _ in units], span[0]) - 1

    def linked(index: int) -> bool:
        return (
            _LINK_TAIL.search(units[index][1]) is not None
            or _LINK_LEAD.match(units[index + 1][1]) is not None
        )

    first = last = here
    while first > max(0, here - _MAX_LINKED) and linked(first - 1):
        first -= 1
    while last + 1 < min(len(units), here + _MAX_LINKED + 1) and linked(last):
        last += 1
    base = units[first][0]
    # A line break inside the group is one the OR joins across; a space keeps every offset.
    group = text[base : units[last][0] + len(units[last][1])].replace("\n", " ")
    bar = span[0] - base
    routes = _routes(group, degrees)
    own = next(route for route in routes if route.start <= bar < route.end)
    # "8+ years of C++, and a Bachelor's degree with 3 years or a Master's with 1": the bar comes
    # before its route's own degree-and-duration pair, so it is a separate bar beside the routes.
    pairs = [m.start() for rx in degrees.values() for m in rx.finditer(group, bar, own.end)]
    if pairs and any(min(pairs) < at < own.end for at, _ in _durations(group)):
        return None
    met = [
        (route.rank, " ".join(group[route.start : route.end].split()))
        for route in routes
        if route is not own
        and route.rank is not None
        and route.years is not None
        and total_years >= route.years
    ]
    return min(met, default=None)


def _rung(name: str) -> int | None:
    """The level a label names, or None for a character that only folds onto one (`İ`)."""
    if name.isdecimal():
        return int(name)
    numerals = "i ii iii iv v".split()
    return numerals.index(name.lower()) + 1 if name.lower() in numerals else None


def higher_rung(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    label: re.Pattern[str],
    degrees: Mapping[int, re.Pattern[str]],
) -> str | None:
    """The label of the ladder rung the bar at `span` sits in, when the posting describes a lower
    one, else None.

    A ladder is two or more DIFFERENT rungs, each a label that opens its own item. A label priced
    on its line ("Engineer II: $130,000") is a pay table and labels nothing. A rung ends at the
    next label, at a line that addresses every applicant, or at the posting's next heading, except
    one directly under the bare label ("Level 2", "Requirements:"). The lowest rung may be
    unlabelled: a posting titled "Developer I" states its own list, then "Developer II" and
    "Developer III". That needs the first label to close a qualifications list, and both that list
    and the first label's own to state a duration AND a degree: each is then a whole list, where a
    prerequisite shared by the levels ("Both levels require 1 year of SQL") is not.
    """
    # (unit index, rung, label, whether the label is all its unit holds)
    labels: list[tuple[int, int, str, bool]] = []
    for index, (offset, unit) in enumerate(units):
        found = label.match(unit)
        if found is None:
            continue
        line_end = text.find("\n", offset)
        if _PAY.search(text, offset, len(text) if line_end < 0 else line_end):
            continue
        rank = _rung(found["rung"])
        if rank is None:
            continue
        # Labels with nothing between them head ONE list ("Developer II", "Developer III", then the
        # bars), so its bars are the lowest one's.
        if labels and labels[-1][3] and labels[-1][0] == index - 1:
            rank = min(rank, labels[-1][1])
        alone = re.search(r"\w", unit[found.end() :]) is None
        labels.append((index, rank, " ".join(found.group(0).split()), alone))
    ranks = {rank for _, rank, _, _ in labels}
    if len(ranks) < 2:
        return None
    lowest = min(ranks)
    if lowest > 1:
        starts = [units[index][0] for index, *_ in labels]
        own = text[starts[0] : starts[1]]
        above = _last_list(text[: starts[0]])
        if (
            _whole_list(own, degrees)
            and _whole_list(above, degrees)
            and _EVERYONE.search(above) is None
        ):
            lowest -= 1
    here = bisect_right([offset for offset, _ in units], span[0]) - 1
    held = next((entry for entry in reversed(labels) if entry[0] <= here), None)
    if held is None or held[1] <= lowest:
        return None
    if any(_EVERYONE.search(unit) for _, unit in units[held[0] : here + 1]):
        return None
    for offset, _unit in units[held[0] + (2 if held[3] else 1) : here + 1]:
        start = text.rfind("\n", 0, offset) + 1
        end = text.find("\n", offset)
        line = text[start : len(text) if end < 0 else end].strip(" \t\r*#•")
        if _looks_like_header(line) or _SECTION_BREAK.fullmatch(line):
            return None
    return held[2]


def _whole_list(text: str, degrees: Mapping[int, re.Pattern[str]]) -> bool:
    return bool(_durations(text)) and any(rx.search(text) for rx in degrees.values())


def _last_list(before: str) -> str:
    """The requirement lists `before` ends with: from the first of its last unbroken run of
    qualification headings, or empty when its last heading is another kind."""
    lines = before.splitlines()
    start = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if _looks_like_header(lines[index]):
            if _LIST_HEADING.search(lines[index]) is None:
                break
            start = index
    return "\n".join(lines[start:])
