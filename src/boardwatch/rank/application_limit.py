"""T451: how many jobs an employer lets one person apply to, read from the job's own text.

TikTok's graduate jobs say "Candidates can apply to a maximum of two positions ... The application
limit is applicable to our Company and its affiliates' jobs globally", and on 2026-12-21 the Apply
list held 96 of them. This module reads that sentence (`read_application_limit`), says which
company names share one limit (`EmployerGroups`), and counts the places left (`GroupPlaces`).

**It holds, and never decides.** A limit is a fact about how many of an employer's jobs are worth
the owner's effort, not about whether any one of them suits the owner, so nothing here is a
verdict or an abstain. A statement this module cannot read is no limit, and the lead stays put.

**What it reads, labelled against every open posting (680,383) on 2026-12-21.** An employer-wide
count of two or more ("up to 5 applications during any rolling 30-day period"), and the forms of
ONE that are plainly employer-wide ("one application per candidate", "one application in 30 days",
"no more than once every 6 months"). It deliberately leaves alone:

* a limit for each posting, or for this programme, region or territory: not the employer's;
* "you only need to apply once": a convenience, not a limit;
* "3 open requisitions at any given time": it frees a place when an application is rejected, and
  the owner's record is not a reliable reading of that.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from boardwatch.core.normalize import normalize_company

#: The user's list of companies that share one limit.
EMPLOYER_GROUPS_FILENAME = "employer-groups.yaml"

#: The window for a limit that states none. Such a limit belongs to a hiring season ("one
#: application per candidate per recruitment cycle"), so a year re-opens it with the next season.
#: It is also the scheduled drain: without it a used limit would hold an employer's jobs for good.
UNSTATED_WINDOW_DAYS = 365

#: The most of a sentence that is quoted back to the owner.
_QUOTE_MAX = 300

_WORDS = {
    word: value
    for value, word in enumerate(
        ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve"),
        start=1,
    )
}
_UNIT_DAYS = {"day": 1, "week": 7, "month": 31, "year": 365}

_NUMBER = rf"(?:{'|'.join(_WORDS)}|\d{{1,3}})"
#: "three (3)" counts once.
_COUNT = rf"(?P<count>{_NUMBER})(?:\s*\(\d{{1,3}}\))?"
_AT_MOST = r"(?:a\s+)?(?:max(?:imum)?\s+of|up\s+to|(?:no|not)\s+more\s+than|at\s+most)"
#: No "additional": "one primary role and up to 3 additional roles" is a limit of four, not three.
_JOBS = (
    r"(?:(?:active|open|total|different|separate)\s+)?"
    r"(?:positions?|jobs?|roles?|openings?|requisitions?|postings?)\b"
)
_ANY = rf"(?:{_JOBS}|(?:(?:active|open|total|separate)\s+)?applications?\b)"

#: Run over LOWERED text, and each starts with a literal: the regex engine then skips straight to
#: the word. That matters because the queue page reads every delivered lead's body.
_MANY = tuple(
    re.compile(pattern)
    for pattern in (
        rf"appl(?:y|ying)\s+(?:(?:to|for)\s+)?{_AT_MOST}\s+{_COUNT}\s+{_JOBS}",
        rf"submit(?:ting)?\s+(?:applications?\s+(?:to|for)\s+)?{_AT_MOST}\s+{_COUNT}\s+{_ANY}",
        rf"candidates?\s+(?:is|are)\s+limited\s+to\s+{_COUNT}\s+{_ANY}",
        rf"applicants?\s+(?:is|are)\s+limited\s+to\s+{_COUNT}\s+{_ANY}",
        rf"you\s+are\s+limited\s+to\s+{_COUNT}\s+{_ANY}",
        rf"limit\s+(?:yourself|(?:your|their)\s+applications)\s+to\s+{_COUNT}\s+{_ANY}",
    )
)
_PERIOD = rf"(?:any\s+|a\s+)?{_NUMBER}[\s-]*(?:day|week|month|year)"
_ONE = tuple(
    re.compile(pattern)
    for pattern in (
        r"one\s+application\s+per\s+(?:candidate|applicant|person)\b",
        rf"one\s+application\s+(?:in|per|every|within)\s+{_PERIOD}",
        rf"applying\s+(?:no\s+)?more\s+than\s+once\s+(?:every|in|per|within)\s+{_PERIOD}",
    )
)
_WINDOW = re.compile(rf"\b(?P<n>{_NUMBER})[\s-]*(?P<unit>day|week|month|year)s?\b")
_AT_A_TIME = re.compile(r"\bat\s+(?:a|any(?:\s+(?:one|given))?|one)\s+time\b")
#: "One application per candidate for each vacancy" limits that vacancy, not the employer.
_PER_JOB = re.compile(
    r"\b(?:per|(?:for|to)\s+(?:each|every|an|any\s+(?:one|single|given)))\s+(?:individual\s+)?"
    r"(?:vacanc|position|posting|role|job|opening|requisition)"
)
_SENTENCE_END = re.compile(r"[.!?;](?=\s|$)|\n")


@dataclass(frozen=True)
class ApplicationLimit:
    """One stated limit: at most `count` applications in any `window_days`."""

    count: int
    #: None when the sentence states no period. See `UNSTATED_WINDOW_DAYS`.
    window_days: int | None
    #: The sentence, cut from the text it was read in.
    quote: str


def _number(text: str) -> int:
    return _WORDS.get(text) or int(text)


def _matches(patterns: Sequence[re.Pattern[str]], text: str) -> list[re.Match[str]]:
    """Every match of any pattern, in the order the text states them."""
    return sorted((m for p in patterns for m in p.finditer(text)), key=lambda m: m.start())


def read_application_limit(body: str) -> ApplicationLimit | None:
    """The first employer-wide application limit `body` states, or None."""
    text = body.lower()
    for match in _matches(_MANY, text):
        count = _number(match["count"])
        # "Only ONE position" is as often about this programme or region as about the employer.
        if count >= 2 and (limit := _limit(body, text, count, match, match.end())) is not None:
            return limit
    for match in _matches(_ONE, text):
        if (limit := _limit(body, text, 1, match, match.start())) is not None:
            return limit
    return None


def _limit(
    body: str, text: str, count: int, match: re.Match[str], window_from: int
) -> ApplicationLimit | None:
    """The limit `match` states, with its sentence's period, or None when the sentence says it is
    for each job or at one time."""
    starts = [m.end() for m in _SENTENCE_END.finditer(text, 0, match.start())]
    stop = _SENTENCE_END.search(text, match.end())
    start, end = starts[-1] if starts else 0, stop.end() if stop else len(text)
    if _PER_JOB.search(text, match.end(), end):
        return None
    window = _WINDOW.search(text, window_from, end)
    if window is None and _AT_A_TIME.search(text, match.end(), end):
        return None
    days = None if window is None else _number(window["n"]) * _UNIT_DAYS[window["unit"]]
    # Lowering can change the length of a few non-English letters, which would shift the cut.
    source = body if len(body) == len(text) else text
    return ApplicationLimit(count, days, " ".join(source[start:end].split())[:_QUOTE_MAX])


@dataclass(frozen=True)
class EmployerGroups:
    """Which company names share one application limit: the user's `employer-groups.yaml`.

    User config and not shipped data, as `leveling-bindings.yaml` is: which companies are one
    employer is a fact about particular companies, and the package names none. Without the file
    every company counts on its own, which holds fewer leads and never a wrong one.
    """

    #: Normalized company name -> group name.
    group_of: Mapping[str, str] = field(default_factory=dict)
    #: Why the file could not be used, for the ranker to print. A typo in an optional file must
    #: not stop a run or the queue page, so it reads as no groups.
    problem: str | None = None

    def key(self, company: str) -> str:
        """What one limit is counted under: the group, or the company on its own."""
        name = normalize_company(company)
        group = self.group_of.get(name)
        # The prefix keeps a lone company from sharing a key with a group of the same name.
        return f"group:{group}" if group is not None else f"company:{name}"


def load_employer_groups(config_dir: Path) -> EmployerGroups:
    path = config_dir / EMPLOYER_GROUPS_FILENAME
    if not path.is_file():
        return EmployerGroups()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return EmployerGroups(problem=f"it cannot be read ({exc})")
    if raw is None:  # an empty file
        return EmployerGroups()
    if not isinstance(raw, dict):
        return EmployerGroups(problem="the top level must be a mapping")
    group_of: dict[str, str] = {}
    for group, names in raw.items():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            return EmployerGroups(problem=f"{group!r} must be a list of company names")
        for name in names:
            if group_of.setdefault(normalize_company(name), str(group)) != str(group):
                return EmployerGroups(problem=f"{name!r} is in two groups")
    return EmployerGroups(group_of)


@dataclass
class GroupPlaces:
    """The places one employer group's limit has already given away."""

    #: When each application to a job that states a limit was submitted; None when unrecorded.
    applied: Sequence[datetime | None] = ()
    #: Leads holding a place: the best ones on the Apply list.
    waiting: int = 0

    def full(self, limit: ApplicationLimit, now: datetime) -> bool:
        """Whether one more job under `limit` would go past it."""
        since = now - timedelta(days=limit.window_days or UNSTATED_WINDOW_DAYS)
        # An application with no recorded date cannot be placed in a window, so it uses no place.
        used = sum(1 for at in self.applied if at is not None and at >= since)
        return used + self.waiting >= limit.count
