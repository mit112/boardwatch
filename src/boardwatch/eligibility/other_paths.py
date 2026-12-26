"""A years bar the posting states that is not THIS person's bar (T474, T483).

All structural, and all read only for a bar that would otherwise reject:

  a second route   "Bachelor's degree and 3 years of experience; or Master's degree and 1 year".
                   The routes are joined by an explicit OR, on one line or across lines, and each
                   states a degree AND its own duration. A bar is waived only by ANOTHER route
                   whose degree and duration the profile meets. A degree in a separate sentence
                   with no OR waives nothing, and neither does one with no duration (D-449).
                   A list whose items each OPEN on a degree and state a duration needs no OR
                   ("Master's degree and 0 years; Bachelor's degree and 2 years"): nobody is asked
                   for all of them. An item that is only preferred is no route (T482).
  a level ladder   "Level 1: 0-2 years ... Level 2: 2+ years ...". A bar inside a HIGHER rung than
                   the lowest one the posting describes is that rung's. The lowest rung's own bars
                   always stand.
  a combination    "3 years of experience, or an equivalent combination of education and
                   experience". It must follow the bar, by an OR or as its own clause; one that
                   follows the degree line belongs to the degree.

  a priced credit  "a Master's degree may substitute for two years": the ad's own number, for a
                   degree above the one the bar starts from.
  a replaced degree  "or 2 years of experience in lieu of a degree": the route of a person who
                   does not have that degree.
  an ability route  "..., or standout evidence of exceptional ability" after the bar, on its line.
  a wished-for list  the bar is in the list under a preference heading, and states no mandate of
                   its own. The list ends where another section or its own shape says it does.
  a degree alone   a route that is a degree with no years, above the degree of the bar's own route,
                   opened by an uppercase OR at a line start or after a semicolon.
  a later level    "... for the Software Engineer 2", where the posting also hires level 1.
  an entry line    the count stands on an entry-level college-graduate line.
  study that counts  "2+ years of experience, including internships": the bar's own line counts
                   internships or academic work, which no profile field holds.
  a beginner's ad  "new graduates are encouraged to apply", "0-2 years of experience", anywhere in
                   the posting. Both of these reach only a bar at most `BEGINNER_REACH` years
                   above the profile: they do not turn "5+ years" into an entry-level job.

Every answer is `unknown`, never `met`: a route's degree field and skill are not compared here.
The words that name a degree, a level label and a combination are the catalog's (`route_degrees`,
`route_link`, `ladder_label`, `combination_escape` and the rest); this module holds only the
structure.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache

from boardwatch.eligibility.detect import (
    _COUNT_WORDS,
    _SECTION_BREAK,
    _looks_like_header,
    governing_headings,
    split_units,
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
# Between two items of a list, and what may stand before the degree an item opens on.
_ITEM_BREAK = re.compile(r"\s*[;\n•‣●·][\s;•‣●·\-*]*")
_ITEM_LEAD = re.compile(r"[\s•‣●·\-*]*(?:an?\s+)?", re.IGNORECASE)
# What may stand before a combination that opens its own sentence.
_OPENING = re.compile(r"\W*(?:or\W+)?", re.IGNORECASE)
# How a degree AFTER a bar joins the bar's own statement ("3 years of experience and a Bachelor's
# degree OR any combination"). Any other degree there starts a new item, which owns what follows.
_DEGREE_JOIN = re.compile(r"(?<!\w)(?:and|with|plus|or)\W+(?:an?\s+|the\s+)?\Z", re.IGNORECASE)
# An item that is wished for is no route ("...; a master's degree and 1-2 years ... preferred").
_WISH = re.compile(
    r"(?<!\w)(?:prefer\w*|desir\w*|ideal\w*|bonus|nice\s+to\s+have|(?:a|an)\s+(?:plus|asset|advantage))"
    r"(?!\w)",
    re.IGNORECASE,
)
_PAY = re.compile(r"[$€£]")
_MAX_SENTENCE = 400
# Where the statement before a credit's verb, or after a bar, stops.
_STATEMENT_END = re.compile(r"[;\n•‣●]|(?<=[a-z)]{2})[.!?]\s")
_ADDED = re.compile(r"\s+(?:additional|more)(?!\w)", re.IGNORECASE)
_NEGATED = re.compile(r"(?<!\w)(?:not|no|cannot|never|in\s+lieu\s+of|without)(?!\w)", re.IGNORECASE)
_EXPERIENCE = re.compile(r"(?<!\w)experience(?!\w)", re.IGNORECASE)
# Between the words that replace a degree and the count they introduce.
_INTRODUCES = re.compile(
    r"[\s,:]*(?:(?:[\w']+\s+){0,4}?must\s+(?:have|possess)\s+)?"
    r"(?:(?:an?\s+)?(?:combined\s+)?(?:minimum(?:\s+of)?|at\s+least)\s*)?",
    re.IGNORECASE,
)
# Between a count and the words that say it replaces a degree: one clause. A wrapped line, which
# goes on in lower case, does not end it; any other line break, a bullet or a sentence does.
_SAME_CLAUSE = re.compile(r"(?:(?!\n(?![ \t]*[a-z]))[^.;•‣●]){0,200}")
# The one OR that joins no alternative: the last of a comma list of fields.
_SERIAL_OR = re.compile(r",[^,.;]{1,40},\s*or(?!\w)")
_OR = re.compile(r"(?<!\w)or(?!\w)")
# Words BEFORE a count introduce it only when they open their own statement, or a comma or colon
# follows them: a run-on list closes one item on them and opens the next with its count.
_OPENS = re.compile(r"(?:\A|[;:.,\n•‣●(]|(?<!\w)or)\s*\Z", re.IGNORECASE)
# "3 years, or in lieu of a degree, 7 years": the words open what follows, not the count before.
_TURNS_AWAY = re.compile(r"(?:(?<!\w)(?:or|and)|[,:(])\W*\Z", re.IGNORECASE)
_ANOTHER = re.compile(r"(?<!\w)(?:additional|another|degree)", re.IGNORECASE)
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
    items = _degree_items(text, degrees)
    named = [(m.start(), rank) for rank, rx in degrees.items() for m in rx.finditer(text)]
    opens = sorted({at for at, _ in durations} | {at for at, _ in named})
    cuts = [0]
    links = [*re.finditer(rf"(?<!\w){_LINK}", text, re.IGNORECASE), *items]
    for link in sorted(links, key=re.Match.start):
        if link in items:
            cuts.append(link.end())
            continue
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


def _degree_items(text: str, degrees: Mapping[int, re.Pattern[str]]) -> list[re.Match[str]]:
    """The breaks in `text` between two list items that each open on a degree and state a
    duration."""
    breaks = list(_ITEM_BREAK.finditer(text))
    whole: list[bool] = []
    for left, right in zip([None, *breaks], [*breaks, None], strict=True):
        start = left.end() if left else 0
        lead = _ITEM_LEAD.match(text, start)
        item = text[start : right.start() if right else len(text)]
        whole.append(
            lead is not None
            and any(rx.match(text, lead.end()) for rx in degrees.values())
            and bool(_durations(item))
            and _WISH.search(item) is None
        )
    return [m for m, left, right in zip(breaks, whole, whole[1:], strict=False) if left and right]


def _linked(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    degrees: Mapping[int, re.Pattern[str]],
) -> tuple[int, int]:
    """The first and last unit of the statement the bar at `span` sits in: its own unit and those
    an OR, or a list of degree items, joins to it."""
    here = bisect_right([offset for offset, _ in units], span[0]) - 1

    def linked(index: int) -> bool:
        pair = f"{units[index][1]}\n{units[index + 1][1]}"
        joint = len(units[index][1])
        return (
            _LINK_TAIL.search(units[index][1]) is not None
            or _LINK_LEAD.match(units[index + 1][1]) is not None
            or any(m.start() <= joint < m.end() for m in _degree_items(pair, degrees))
        )

    first = last = here
    while first > max(0, here - _MAX_LINKED) and linked(first - 1):
        first -= 1
    while last + 1 < min(len(units), here + _MAX_LINKED + 1) and linked(last):
        last += 1
    return first, last


def combination(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    escape: re.Pattern[str],
    degrees: Mapping[int, re.Pattern[str]],
) -> tuple[int | None, str] | None:
    """The combination of education and experience the bar at `span` accepts instead, as (the lowest
    degree its own statement names or None, its text), or None when it accepts none."""
    first, last = _linked(text, units, span, degrees)
    end = units[last][0] + len(units[last][1])
    # The next sentence is read only when it OPENS on the combination: further in, the words before
    # it are what it replaces ("Bachelor's degree, or an equivalent combination of ...").
    follows = units[last + 1] if last + 1 < len(units) else (end, "")
    for found in escape.finditer(text, span[1], follows[0] + len(follows[1])):
        before = text[span[1] : found.start()]
        if found.start() >= end:
            joined = _OPENING.fullmatch(text, follows[0], found.start()) is not None
        else:
            joined = bool(_LINK_TAIL.search(before)) or before.rstrip().endswith(";")
        # "3 years of Java; 3 years of Python or a combination": it is the second item's own.
        if found.start() < end and ";" in before and _durations(before.rpartition(";")[2]):
            continue
        degree = min((m.start() for rx in degrees.values() for m in rx.finditer(before)), default=0)
        if not joined or (degree and not _DEGREE_JOIN.search(before[:degree])):
            continue
        statement = text[units[first][0] : found.start()]
        named = [rank for rank, rx in degrees.items() if rx.search(statement)]
        line = re.split(r"[.;\n]", text[found.start() :], maxsplit=1)[0]
        return min(named, default=None), " ".join(line.split())
    return None


def _as_or(link: re.Match[str]) -> str:
    """An OR of the link's own length, so every offset stays."""
    return "or".ljust(len(link.group()))


# A posting is asked about once for each bar it misses, so what its whole body says is read once
# and kept for the next bar.
@lru_cache(maxsize=1)
def _linked_by_or(link: re.Pattern[str], text: str) -> str:
    return link.sub(_as_or, text)


def second_route(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    degrees: Mapping[int, re.Pattern[str]],
    total_years: int,
    link: re.Pattern[str] | None,
) -> tuple[int, str] | None:
    """The cheapest OTHER route beside the bar at `span` whose duration `total_years` meets, as
    (the degree rank it asks for, its text), or None. The caller compares the degree. `link` is
    other wording that joins two routes as an OR does."""
    if link is not None and (linked := _linked_by_or(link, text)) != text:
        text = linked
        units = [(offset, text[offset : offset + len(unit)]) for offset, unit in units]
    first, last = _linked(text, units, span, degrees)
    base = units[first][0]
    group = text[base : units[last][0] + len(units[last][1])]
    bar = span[0] - base
    routes = _routes(group, degrees)
    own = next(route for route in routes if route.start <= bar < route.end)
    # "8+ years of C++, and a Bachelor's degree with 3 years or a Master's with 1": the bar comes
    # before its route's own degree-and-duration pair, so it is a separate bar beside the routes.
    pairs = [m.start() for rx in degrees.values() for m in rx.finditer(group, bar, own.end)]
    if pairs and any(min(pairs) < at < own.end for at, _ in _durations(group)):
        return None
    # "... Bachelor's degree and 5 years; all applicants must have 4 years of Java": a clause after
    # a whole route that no OR opens is a requirement of its own.
    for stop in _ITEM_BREAK.finditer(group, own.start, bar):
        route_before = group[own.start : stop.start()]
        if (
            _durations(route_before)
            and any(rx.search(route_before) for rx in degrees.values())
            and _LINK_LEAD.match(group, stop.end()) is None
            and _LINK_TAIL.search(route_before) is None
        ):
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


@dataclass(frozen=True)
class _Credits:
    """What a posting says degrees are worth: each credit as (start, end, the degree's rank or None
    for "each higher-level degree", years), the body with those sentences blanked, and the ranks of
    the degrees it names outside them."""

    stated: tuple[tuple[int, int, int | None, float], ...]
    rest: str
    named: tuple[int, ...]


@lru_cache(maxsize=1)
def _credits(
    verb: re.Pattern[str],
    each_higher: re.Pattern[str],
    degrees: tuple[tuple[int, re.Pattern[str]], ...],
    text: str,
) -> _Credits:
    stated: list[tuple[int, int, int | None, float]] = []
    for found in verb.finditer(text):
        at, to = found.span()
        # The sentence is looked for over a bounded stretch: a longer run of words is no sentence.
        low = max(0, at - _MAX_SENTENCE)
        start = max((m.end() for m in _STATEMENT_END.finditer(text, low, at)), default=low)
        # "two additional years": the word is blanked, so every offset stays.
        duration = _DURATION.match(_ADDED.sub(lambda m: " " * len(m[0]), text[to : to + 40]))
        if duration is None or duration["count"] is None:
            continue
        before = text[start:at]
        each = each_higher.search(before)
        named = [(m.end(), rank) for rank, rx in degrees for m in rx.finditer(before)]
        # The degree is what the verb is about: "experience" between them is the subject instead.
        if each is None and (not named or _EXPERIENCE.search(before, max(named)[0])):
            continue
        if _NEGATED.search(before):
            continue
        years = _durations(duration.group())[0][1]
        credited = None if each else min(rank for _, rank in named)
        stated.append((start, to + duration.end(), credited, years))
    kept: list[str] = []
    done = 0
    for start, end, _, _ in stated:
        if end > done:
            kept += [text[done : max(done, start)], " " * (end - max(done, start))]
            done = end
    rest = "".join([*kept, text[done:]])
    outside = tuple(rank for rank, rx in degrees if rx.search(rest)) if stated else ()
    return _Credits(tuple(stated), rest, outside)


def priced_credit(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    verb: re.Pattern[str],
    each_higher: re.Pattern[str],
    degrees: Mapping[int, re.Pattern[str]],
    attained: int | None,
) -> tuple[float, str] | None:
    """The most years a degree the profile holds is stated to be worth beside the bar at `span`,
    as (years, the ad's sentence), or None. With no degree in the profile (`attained` None) every
    stated credit counts, so the caller can name the missing field.

    The credit counts only for a degree ABOVE the lowest one the bar's own statement names, or,
    when that names none, the lowest one the posting names outside its credits. "Each higher-level
    degree" counts once for each degree above that one, which is a bachelor's when none is named.
    """
    credits = _credits(verb, each_higher, tuple(degrees.items()), text)
    if not credits.stated:
        return None
    first, last = _linked(text, units, span, degrees)
    statement = credits.rest[units[first][0] : units[last][0] + len(units[last][1])]
    own = [rank for rank, rx in degrees.items() if rx.search(statement)]
    base = min(own or credits.named, default=None)
    held = max(degrees) if attained is None else attained
    worth: list[tuple[float, int, int]] = []
    for start, end, rank, years in credits.stated:
        if rank is None:
            floor = base if base is not None else sorted(degrees)[2]
            times = sum(floor < step <= held for step in degrees)
        else:
            times = int((base is None or rank > base) and rank <= held)
        if times:
            worth.append((times * years, start, end))
    if not worth:
        return None
    most, start, end = max(worth)
    return most, " ".join(text[start:end].split())


def replaced_degree(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    replaces: re.Pattern[str],
    degrees: Mapping[int, re.Pattern[str]],
    ordinary: int,
) -> tuple[int, str] | None:
    """The degree the bar at `span` stands in for, as (its rank, the words), or None. The words
    name it; else the bar's statement does; else it is `ordinary`.

    The words speak of ONE count. When they open a line or a sentence, or a comma or colon after
    them introduces a count, it is the count after them and never one before. A count before them
    is theirs only with no other duration, no "or" and no line or sentence break in between."""
    count = _DURATION.search(text, span[0], span[1])
    ends = count.end() if count else span[1]
    for found in replaces.finditer(text, max(0, span[0] - 120), span[1] + 260):
        if found.end() <= span[0]:
            between = _INTRODUCES.fullmatch(text, found.end(), span[0])
            opens = _OPENS.search(text, max(0, found.start() - 20), found.start())
            if between is None or not (opens or re.match(r"\s*[,:]", between.group())):
                continue
        else:
            gap = text[ends : max(ends, found.start())]
            if (
                found.start() < ends
                or _SAME_CLAUSE.fullmatch(gap) is None
                or _OR.search(_SERIAL_OR.sub(",", gap))
                or _ANOTHER.search(gap)
                # A school-leaving certificate is no degree. Searched in the body, not in `gap`:
                # "BS" is a degree by the word after it.
                or _names_degree(text, ends, found.start(), degrees)
                or _TURNS_AWAY.search(gap)
                or _durations(gap)
                or _points_on(text, found)
            ):
                continue
        named = [rank for rank, rx in degrees.items() if rx.search(found.group())]
        if not named:
            first, last = _linked(text, units, span, degrees)
            statement = text[units[first][0] : units[last][0] + len(units[last][1])]
            # A school-leaving certificate is no degree.
            named = [r for r, rx in degrees.items() if r > min(degrees) and rx.search(statement)]
        quote = text[min(span[0], found.start()) : max(span[1], found.end())]
        return min(named, default=ordinary), " ".join(quote.split())
    return None


def _names_degree(
    text: str, start: int, end: int, degrees: Mapping[int, re.Pattern[str]]
) -> bool:
    """Whether a degree is named between the two offsets."""
    return any(
        (held := rx.search(text, start, end + 20)) is not None and held.start() < end
        for rank, rx in degrees.items()
        if rank > min(degrees)
    )


def _points_on(text: str, found: re.Match[str]) -> bool:
    """Whether a comma or colon after the words at `found` introduces a count: then that one is
    theirs. (A line or sentence they open is kept from the count before by `_SAME_CLAUSE`.)"""
    follows = re.compile(r"\s*[,:]").match(text, found.end())
    if follows is None:
        return False
    head = _INTRODUCES.match(text, follows.end())
    assert head is not None  # every part of it is optional
    return _DURATION.match(text, head.end()) is not None


def ability_route(text: str, span: tuple[int, int], phrase: re.Pattern[str]) -> str | None:
    """The words after the bar at `span`, on its line and in its clause, that offer ability instead
    of the years, or None."""
    stop = _STATEMENT_END.search(text, span[1])
    found = phrase.search(text, span[1], stop.start() if stop else len(text))
    if found is None or _durations(text[span[1] : found.start()]):
        return None
    return " ".join(found.group().split())


def preference_list(
    text: str,
    span: tuple[int, int],
    heading: re.Pattern[str],
    section_end: re.Pattern[str],
    mandate: re.Pattern[str],
) -> str | None:
    """The preference heading whose own list the bar at `span` stands in, or None.

    The heading is a whole line above the bar, and detection must give the bar to it: every line
    detection knows to end a heading's reach ends this list too. So does a line `section_end`
    knows. A bar that states its own mandate on its line, or stands behind a label of its own
    there, is no wish.
    """
    start = text.rfind("\n", 0, span[0]) + 1
    end = text.find("\n", span[0])
    bar_line = text[start : len(text) if end < 0 else end]
    if ":" in text[start : span[1]] or mandate.search(bar_line):
        return None
    above = text[:start].split("\n")[:-1]
    for index in range(len(above) - 1, -1, -1):
        line = above[index].strip()
        # An unbalanced `**` is no emphasis detection reads as this heading.
        if heading.fullmatch(line) and not line.count("**") % 2:
            break
        if section_end.match(line):
            return None
    else:
        return None
    at = sum(len(entry) + 1 for entry in above[:index])
    stop = at + len(above[index])
    # Three headings detection does not know: "Additional or preferred qualifications", a bonus list
    # ("Bonus points if you have") and one it knows behind markdown marks. Each is read as `Bonus`
    # here only, so no other bar's reach moves. That is the shortest heading the catalog lists: a
    # longer word would move every offset after it. "Preferred skills" in sentence case stays
    # unread (T433).
    bare = line.strip(" \t•‣●-*#_:")
    if not _looks_like_header(line) and (
        bare.lower().startswith(("additional or preferred", "bonus")) or _looks_like_header(bare)
    ):
        text = f"{text[:at]}{'Bonus'.ljust(stop - at)}{text[stop:]}"
    offsets, governing = _governors(text)
    governor = governing[bisect_right(offsets, span[0]) - 1]
    if governor is None or not at <= offsets[governor] < stop:
        return None
    return line


# Read once for a posting and kept for its next bar, as `_linked_by_or` is.
@lru_cache(maxsize=1)
def _governors(text: str) -> tuple[list[int], list[int | None]]:
    units = [unit for unit in split_units(text, "sentence") if unit[1].strip()]
    return [offset for offset, _ in units], governing_headings(text, units)


# A route that is a degree alone is one short phrase; a longer piece holds other requirements.
_MAX_DEGREE_ALONE = 260


def degree_alone(
    text: str,
    units: list[tuple[int, str]],
    span: tuple[int, int],
    link: re.Pattern[str],
    degrees: Mapping[int, re.Pattern[str]],
) -> tuple[int, str] | None:
    """The cheapest OTHER route beside the bar at `span` that is a degree with no years, above the
    lowest degree of the bar's own route, as (its rank, its text), or None. `link` is the OR that
    opens such a route. The caller compares the degree."""
    first, last = _linked(text, units, span, degrees)
    base = units[first][0]
    group = text[base : units[last][0] + len(units[last][1])]
    links = [found.span() for found in link.finditer(group)]
    starts = [0, *(end for _, end in links)]
    ends = [*(start for start, _ in links), len(group)]
    pieces = [group[a:z] for a, z in zip(starts, ends, strict=True)]
    here = bisect_right(starts, span[0] - base) - 1
    own = [rank for rank, rx in degrees.items() if rx.search(pieces[here])]
    if not own:
        return None
    found: list[tuple[int, str]] = []
    for index, piece in enumerate(pieces):
        ranks = [rank for rank, rx in degrees.items() if rx.search(piece)]
        if (
            index != here
            and ranks
            and min(own) < min(ranks)
            and len(piece) < _MAX_DEGREE_ALONE
            and not _durations(piece)
            and _WISH.search(piece) is None
        ):
            found.append((min(ranks), " ".join(piece.split())))
    return min(found, default=None)


def later_level(text: str, span: tuple[int, int], phrase: re.Pattern[str]) -> str | None:
    """The words after the bar at `span`, in its sentence, that give it to a later level of a role
    the posting also hires at level 1, or None."""
    stop = _STATEMENT_END.search(text, span[1])
    found = phrase.search(text, span[1], stop.start() if stop else len(text))
    if found is None:
        return None
    # "May guide software engineer I in ..." names a colleague, not a level the posting hires.
    lowest = rf"(?<!\w){re.escape(found['noun'])}\s+(?:1|(?-i:I))(?!\w|\.\w|\s+(?-i:[a-z]))"
    if re.search(lowest, text, re.IGNORECASE) is None:
        return None
    return " ".join(found.group().split())


def entry_line(text: str, span: tuple[int, int], label: re.Pattern[str]) -> str | None:
    """The line the count at `span` stands on, when `label` introduces it there, or None."""
    start = text.rfind("\n", 0, span[0]) + 1
    if label.search(text, start, span[0]) is None:
        return None
    end = text.find("\n", span[0])
    return " ".join(text[start : len(text) if end < 0 else end].split())


#: How many years above the profile a bar may stand and still be met by study, or waived for a
#: beginner (T530).
BEGINNER_REACH = 2


def study_counts(text: str, span: tuple[int, int], phrase: re.Pattern[str]) -> str | None:
    """The bar at `span` and the words on its line that count internships or academic work towards
    it, or None. `phrase` is matched AT the bar, so it can refuse a line that excludes them."""
    end = text.find("\n", span[1])
    found = phrase.match(text, span[0], len(text) if end < 0 else end)
    return None if found is None else " ".join(found.group().split())


def beginner_welcome(text: str, phrase: re.Pattern[str]) -> str | None:
    """The words by which the posting itself invites people with no years, or None."""
    found = phrase.search(text)
    return None if found is None else " ".join(found.group().split())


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
