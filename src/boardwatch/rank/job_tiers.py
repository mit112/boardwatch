"""How much a listed job is worth hurrying for: gold, silver, bronze, or a staffing firm's.

For the jobs the owner applies to by hand. A tier orders the owner's day and nothing else: it is not
a verdict, it changes no lane and no slate, and nothing under `boardwatch/eligibility/` imports it.

Gold asks for four things at once: the ad says it takes someone starting out, a top employer, the
judge cleared it, and it is new. Silver misses one of them in a way that still leaves a good job.
Bronze is the rest. A staffing firm's job is apart from all three, whatever else it has.

A TOP employer is one the owner lists, or one with at least `TOP_FILINGS` visa filings for computing
jobs. The lists are the owner's, in `<config_dir>/job-tiers.toml`; the repository ships none. With
no file only the filings speak. An entry in the file outranks the filings, in both directions.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from boardwatch.rank.leveling import FieldTier, clauses
from boardwatch.rank.seniority_gate import trailing_level_token
from boardwatch.rank.sponsors import SponsorIndex, employer_keys, normalize_employer

CONFIG_FILENAME = "job-tiers.toml"

TOP_FILINGS = 100
#: A gold job is at most this old. Older, it is silver for as long as it is open.
GOLD_DAYS = 14
#: A top employer's job that states no level is silver up to this age.
NO_LEVEL_DAYS = 30

_ROLE = r"\b(?:sde|swe|engineer|developer|programmer|analyst)"
_HIGHER = r"(?:[2-9]|iii?|iv|v)\b"
#: The end of the title, or of a part of it: "Engineer - 2" is a level, "Engineer - 4 Month" is not.
_PART_ENDS = r"(?=\s*(?:$|[-\u2013\u2014,()|:]|/\s*\d))"
#: A level of 2 or more. "Engineer 1/2" and "Engineer I/II" start at the first level: not one.
_HIGHER_LEVEL = re.compile(
    # "SDE2", "Engineer-2", "Engineer 2/3", "Developer III", "Engineer L4"; not "6 months".
    rf"{_ROLE}(?:\s*|-)(?:l-?)?{_HIGHER}(?!\s*&|\s*-?\s*(?:d|years?|yrs?|months?|weeks?)\b)"
    # "Engineer - 2", "Engineer, 2", "Engineer (2)".
    rf"|{_ROLE}\s*[-\u2013\u2014,(]\s*{_HIGHER}{_PART_ENDS}"
    rf"|\blevel\s*[-:]?\s*{_HIGHER}"
    # "Backend Engineer, Payments, L4"; not the network layers of "L2/L3".
    rf"|\bl-?[2-9]\b{_PART_ENDS}",
    re.IGNORECASE,
)


class Tier(StrEnum):
    GOLD = "gold"
    SILVER = "silver"
    BRONZE = "bronze"
    STAFFING = "staffing"


class TierReason(StrEnum):
    """Why a job is in its tier. Closed: each reason belongs to exactly one tier."""

    NEW_GRAD_TOP = "new_grad_top"
    NEW_GRAD_TOP_OLDER = "new_grad_top_older"
    NEW_GRAD_SMALLER = "new_grad_smaller"
    TOP_A_YEAR = "top_a_year"
    TOP_NO_LEVEL = "top_no_level"
    TOP_NO_LEVEL_OLDER = "top_no_level_older"
    TOP_HIGHER_LEVEL = "top_higher_level"
    NEW_GRAD_NO_RECORD = "new_grad_no_record"
    NOT_JUDGED = "not_judged"
    IN_DOUBT = "in_doubt"
    OWN_AD_REJECTED = "own_ad_rejected"
    OTHER = "other"
    STAFFING = "staffing"


TIER_OF: dict[TierReason, Tier] = {
    TierReason.NEW_GRAD_TOP: Tier.GOLD,
    TierReason.NEW_GRAD_TOP_OLDER: Tier.SILVER,
    TierReason.NEW_GRAD_SMALLER: Tier.SILVER,
    TierReason.TOP_A_YEAR: Tier.SILVER,
    TierReason.TOP_NO_LEVEL: Tier.SILVER,
    TierReason.TOP_NO_LEVEL_OLDER: Tier.BRONZE,
    TierReason.TOP_HIGHER_LEVEL: Tier.BRONZE,
    TierReason.NEW_GRAD_NO_RECORD: Tier.BRONZE,
    TierReason.NOT_JUDGED: Tier.BRONZE,
    TierReason.IN_DOUBT: Tier.BRONZE,
    TierReason.OWN_AD_REJECTED: Tier.BRONZE,
    TierReason.OTHER: Tier.BRONZE,
    TierReason.STAFFING: Tier.STAFFING,
}


class JobTiersConfig(BaseModel):
    """The file's shape. `extra="forbid"` so a misspelled key is reported, never silently unused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    top_employers: tuple[str, ...] = ()
    staffing_firms: tuple[str, ...] = ()
    #: An employer whose jobs stand on another one's board: name on the ad = name on the board.
    boards: dict[str, str] = {}

    @model_validator(mode="after")
    def _one_answer_per_employer(self) -> JobTiersConfig:
        both = _keys(self.top_employers) & _keys(self.staffing_firms)
        if both:
            raise ValueError(
                f"{', '.join(sorted(both))}: in top_employers and in staffing_firms; "
                "an employer has one answer"
            )
        return self


def _keys(names: tuple[str, ...]) -> frozenset[str]:
    return frozenset(key for name in names if (key := normalize_employer(name)))


@dataclass(frozen=True)
class EmployerLists:
    top: frozenset[str] = frozenset()
    staffing: frozenset[str] = frozenset()
    #: `JobTiersConfig.boards`, both names normalized.
    boards: Mapping[str, str] = field(default_factory=dict)
    problem: str | None = None


def load_employer_lists(config_dir: Path) -> EmployerLists:
    """Read the owner's lists. Never raises: an unreadable file is empty lists and a `problem` to
    show, because half of a list someone wrote is not the list. No file is no problem."""
    path = config_dir / CONFIG_FILENAME
    try:
        config = JobTiersConfig.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return EmployerLists()
    except (OSError, ValueError, ValidationError) as exc:
        return EmployerLists(problem=f"{path}: {exc}")
    return EmployerLists(
        top=_keys(config.top_employers),
        staffing=_keys(config.staffing_firms),
        boards={normalize_employer(ad): normalize_employer(board)
                for ad, board in config.boards.items()},
    )


@dataclass(frozen=True)
class Employer:
    top: bool
    #: `None`: no record and no list says.
    staffing: bool | None
    #: Seen filing for a computing job.
    files_visas: bool


def read_employer(name: str, index: SponsorIndex, lists: EmployerLists) -> Employer:
    # The name as written answers first; `employer_keys` then drops a bracket that only decorates.
    key = next(
        (k for k in employer_keys(name) if k in lists.staffing or k in lists.top), None
    )
    record = index.lookup(name)
    filings = 0 if record is None else record.computing_rows
    if key in lists.staffing:
        staffing: bool | None = True
    elif key in lists.top:
        staffing = False
    else:
        staffing = index.is_staffing(name)
    top = key in lists.top or (staffing is not True and filings >= TOP_FILINGS)
    return Employer(top=top, staffing=staffing, files_visas=filings > 0)


def board_employer(name: str, index: SponsorIndex, lists: EmployerLists) -> str:
    """The employer whose board holds the jobs posted under `name`. Two names of one employer give
    one answer: they file under one name, or the owner's `[boards]` joins them."""
    boards = {index.aliases.get(ad, ad): board for ad, board in lists.boards.items()}
    keys = employer_keys(name)
    key = next(
        (k for k in keys if k in index.aliases or k in lists.boards or k in boards), keys[-1]
    )
    key = index.aliases.get(key, key)
    board = boards.get(key, key)
    return index.aliases.get(board, board)


def names_a_higher_level(title: str) -> bool:
    """Whether `title` names a level of 2 or more: "Software Developer 3", "SDE2", "Level 4".

    Numbers mean different things at different employers, so this rejects nothing. It only keeps
    such a title from being called one that states no level.
    """
    token = trailing_level_token(title) or ""
    return _HIGHER_LEVEL.search(title) is not None or (token.isdigit() and int(token) >= 2)


def says_entry(title: str, body: str, field: FieldTier) -> bool:
    """Whether the ad itself says it takes someone starting out: its title ("New Grad", "Engineer
    I"), or a sentence such as "0 to 2 years". A sentence does not speak for a title that names a
    higher level: "QA Engineer 2" is not a new-grad job because its ad mentions one."""
    if field.has_entry_veto(title):
        return False
    if field.has_entry_marker(title):
        return True
    return not names_a_higher_level(title) and (
        field.tier_title(title)
        or _states_entry(title, body, field)
        or field.tier_clause(body, field.tier_hints)
    )


def _states_entry(title: str, body: str, field: FieldTier) -> bool:
    return field.asks_for_entry(title, body) or field.tier_clause(body, field.tier_statements)


#: "1+ years", "one (1) year", "1-3 years", as `leveling.clauses` writes them. Not "0-1 years",
#: "less than 1 year", "within 1 year" or "a 1 year rotational program".
_A_YEAR = re.compile(
    r"(?<!\d )(?<![\d.$])(?<!\b0 to )(?<!\b0 or )(?<!less than )(?<!under )(?<!up to )"
    r"(?<!within )(?<!last )(?<!past )"
    r"(?:1|one)(?: \(1\))?(?P<more> ?\+| plus| or more|(?: to)? [2-5] ?\+?)?"
    r" (?:years?|yrs?)(?:\(s\))?(?!\w)"
    r"(?!,? (?:\w+ ){0,2}(?:program|rotation|contract|assignment)\b)"
)
_WISH = re.compile(r"\bprefer|\bdesir(?:ed|able)\b|\bnice to have|\bbonus\b|\ba plus\b")
_STUDY = re.compile(
    r"\bintern(?:s|ships?)?\b|\bco ?ops?\b|\bacademic|\bcoursework|\b(?:school|class) projects?\b"
)
_NOT_STUDY = re.compile(r"\b(?:non|no) intern|\bnot (?:count|includ)|\bexclud|\boutside of\b")


def asks_for_a_year(title: str, body: str, field: FieldTier) -> bool:
    """Whether the ad asks for about a year of work and never plainly says it takes a new graduate.

    A wish does not ask, and neither does a year that internships or coursework may fill. "New Grad"
    in the title, or "0 years" in the text, stands beside such a line: many ads count the year from
    one of several starting points. "Engineer I" does not: at some employers it means a year.
    """
    if _states_entry(title, body, field):
        return False
    for clause in clauses(body):
        if (found := _A_YEAR.search(clause)) is None or _WISH.search(clause):
            continue
        if _STUDY.search(clause) and not _NOT_STUDY.search(clause):
            continue
        if found["more"] or "experience" in clause:
            return True
    return False


@dataclass(frozen=True)
class JobFacts:
    title: str
    #: `says_entry`.
    says_entry: bool
    #: `asks_for_a_year`.
    asks_for_a_year: bool
    #: The judge's answer; `None` when it has not read the job.
    judged: str | None
    #: Some check holds the job, or speaks against it.
    contradicted: bool
    #: Days since it was posted, or since it was found when the employer gives no date.
    age_days: int


def tier_reason(job: JobFacts, employer: Employer, *, needs_sponsorship: bool) -> TierReason:
    """The one reason a job is in its tier. The first that holds, in this order."""
    if employer.staffing is True:
        return TierReason.STAFFING
    if job.contradicted:
        return TierReason.IN_DOUBT
    if job.judged is None:
        return TierReason.NOT_JUDGED
    if job.judged != "eligible":
        return TierReason.IN_DOUBT
    # At a top employer a job that asks for a year is silver, not gold (owner, 2026-12-26).
    if job.says_entry and not (employer.top and job.asks_for_a_year):
        if employer.top:
            fresh = job.age_days <= GOLD_DAYS
            return TierReason.NEW_GRAD_TOP if fresh else TierReason.NEW_GRAD_TOP_OLDER
        if employer.files_visas or not needs_sponsorship:
            return TierReason.NEW_GRAD_SMALLER
        return TierReason.NEW_GRAD_NO_RECORD
    if not employer.top:
        return TierReason.OTHER
    if names_a_higher_level(job.title):
        return TierReason.TOP_HIGHER_LEVEL
    if job.age_days > NO_LEVEL_DAYS:
        return TierReason.TOP_NO_LEVEL_OLDER
    return TierReason.TOP_A_YEAR if job.asks_for_a_year else TierReason.TOP_NO_LEVEL
