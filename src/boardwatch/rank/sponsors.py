"""Which employers have been seen filing H-1B labor condition applications for computing jobs.

A lookup over a local data file (`<config_dir>/sponsors.json`, written by `boardwatch sponsors
build` from the US Department of Labor's public LCA disclosure files). The repository ships no data.

A record is EVIDENCE THAT AN EMPLOYER FILED. No record is not evidence that it does not: a new
company, a renamed one, a name that normalizes differently, and an employer outside the source
files all look the same. Nothing here may therefore be spelled "does not sponsor". The positive
flag a caller derives from a record is `sponsor_seen`; the absence of a record carries no flag.

This signal never touches eligibility. Nothing under `boardwatch/eligibility/` imports it.

Matching is EXACT on the normalized name. No prefix, no fuzzy, no substring: a loose match turns a
different company into a false green flag, and that is the only failure that matters here. A company
that posts under one name and files under another is joined only by `sponsor-aliases.txt` beside the
data file, which a person writes: one `posted name = filed name` a line, `#` for a comment.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from boardwatch.eligibility.facts import Facts
from boardwatch.rank.location_data import NON_US_COUNTRIES, US_COUNTRY_SEGMENTS

SPONSORS_FILENAME = "sponsors.json"
EXCLUSIONS_FILENAME = "sponsor-exclusions.txt"
ALIASES_FILENAME = "sponsor-aliases.txt"
FORMAT_VERSION = 1

# A normalized name shorter than this is never matched: it is a common word, not an employer.
MIN_KEY_LENGTH = 4

STAFFING_MIN_COMPUTING_ROWS = 5
STAFFING_SHARE = 0.3

# Legal-form words, dropped from the END of a name. `usa`, `us`, `america`, `holdings` and `group`
# are deliberately absent: removing them merges different companies.
_LEGAL_SUFFIXES = frozenset(
    {
        "inc",
        "llc",
        "llp",
        "lp",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "co",
        "company",
        "plc",
        "pllc",
        "gmbh",
        "na",
    }
)
_DBA = re.compile(r"\s(?:dba|d/b/a)\s")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")

_TRAILING_BRACKET = re.compile(r"^(?P<head>.*?)\s*\((?P<inner>[^()]*)\)\s*$")
#: "NYSE: WELL", "NASDAQ:EA".
_STOCK_TICKER = re.compile(
    r"(?:nyse(?: ?american| arca)?|nasdaq(?: ?gs)?|amex|lse|tsxv?|asx|nse|bse|hkex|sehk|six|sgx|krx"
    r"|jse|tse|fra|etr|xetra|euronext|otc(?:qb|qx|markets)?)\s*:\s*[a-z0-9.\-]{1,10}",
    re.IGNORECASE,
)
_COUNTRY_FORMS = NON_US_COUNTRIES | US_COUNTRY_SEGMENTS | {"uk"}
_SMALL_WORDS = frozenset({"and", "for", "of", "the"})


def normalize_employer(name: str) -> str:
    """The exact-match key for an employer name. Empty when nothing usable survives."""
    # NFKD splits an accented letter into base letter and combining mark; the ASCII encode drops
    # the mark (so `Décor` is `decor`, not `de cor`), emoji and a curly apostrophe. The straight
    # apostrophe is dropped to match, so `Kohl's` and `Kohl’s` are one name, `kohls`.
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    text = text.replace("'", "")
    text = _DBA.split(f" {text} ", maxsplit=1)[0]
    tokens = _NOT_ALNUM.sub(" ", text.replace("&", " and ")).split()
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _is_initials(short: str, long: str) -> bool:
    letters = short.casefold().replace(".", "")
    words = normalize_employer(long).split()
    return len(letters) > 1 and letters in (
        "".join(word[0] for word in words),
        "".join(word[0] for word in words if word not in _SMALL_WORDS),
    )


def employer_keys(name: str) -> tuple[str, ...]:
    """The keys an employer name may be known by, the name as written first (T559).

    The second is the name without ONE trailing bracket, where that bracket holds a stock ticker
    with its exchange, a country, or the name's own initials (either way round). Any other bracket
    may name another company, such as a dealer's, so it stays.
    """
    written = normalize_employer(name)
    if (found := _TRAILING_BRACKET.match(name)) is None:
        return (written,)
    head, inner = found["head"].strip(), found["inner"].strip()
    if not (
        _STOCK_TICKER.fullmatch(inner)
        or inner.casefold() in _COUNTRY_FORMS
        or _is_initials(inner, head)
        or _is_initials(head, inner)
    ):
        return (written,)
    bare = normalize_employer(head)
    return (written, bare) if bare else (written,)


class SponsorRecord(BaseModel):
    """What the source files say about one employer, over the rows that were counted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    feins: tuple[str, ...]
    certified_rows: int
    computing_rows: int
    computing_new_employment_rows: int
    computing_low_wage_rows: int
    secondary_entity_rows: int
    naics2: str
    state: str
    latest_decision: str | None

    @property
    def staffing(self) -> bool:
        """Most likely a staffing or consulting firm: at least three in ten of its certified filings
        put the worker at another company. Fewer than five computing filings say too little."""
        return (
            self.computing_rows >= STAFFING_MIN_COMPUTING_ROWS
            and self.secondary_entity_rows >= STAFFING_SHARE * max(1, self.certified_rows)
        )


class SponsorsFile(BaseModel):
    """The file's shape. `extra="forbid"` so a stray key is reported, never silently unused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format: int
    built: str
    sources: tuple[dict[str, object], ...]
    employers: dict[str, SponsorRecord]
    #: Names that place at least half their workers at other companies. They carry no record. A file
    #: built before this key says nothing about them.
    staffing: tuple[str, ...] = ()


@dataclass(frozen=True)
class SponsorIndex:
    records: dict[str, SponsorRecord]
    exclusions: frozenset[str]
    problem: str | None
    #: normalized posted name -> normalized filed name.
    aliases: Mapping[str, str] = field(default_factory=dict)
    staffing: frozenset[str] = frozenset()

    def _filed_name(self, company_name: str) -> str | None:
        """The key this company files under, or None for a name that must not be matched.

        An alias is written by hand, so it may name a company shorter than `MIN_KEY_LENGTH`. An
        exclusion still wins over it."""
        keys = employer_keys(company_name)
        known = (self.exclusions, self.aliases, self.records, self.staffing)
        key = next((k for k in keys if any(k in names for names in known)), keys[-1])
        if key in self.exclusions:
            return None
        if key in self.aliases:
            return self.aliases[key]
        return key if len(key) >= MIN_KEY_LENGTH else None

    def lookup(self, company_name: str) -> SponsorRecord | None:
        """The record for exactly this employer, or None. None means no record, nothing more."""
        key = self._filed_name(company_name)
        return None if key is None else self.records.get(key)

    def is_staffing(self, company_name: str) -> bool | None:
        """Whether its filings read like a staffing or consulting firm's. None: no record says."""
        key = self._filed_name(company_name)
        if key is None:
            return None
        if key in self.staffing:
            return True
        record = self.records.get(key)
        return None if record is None else record.staffing


def facts_need_sponsorship(facts: Facts) -> bool:
    """True only when the stored fact says so. Absent (None) and False are both inactive.

    A read of the declared bit and nothing else: no inference from `status`, so a profile that
    never answered the question never turns this signal on.
    """
    work_auth = facts.work_authorization
    return work_auth is not None and work_auth.needs_sponsorship is True


def load_sponsor_index(config_dir: Path) -> SponsorIndex:
    """Read the data file and the exclusions. Never raises; a failure lands in `problem`.

    A missing data file is an empty index with a problem, so a caller can say the signal is absent
    rather than render every company as unknown without a reason. An exclusions file that exists
    but cannot be read also yields an empty index: a name someone reviewed as wrong must not come
    back as a match because its file was unreadable. An aliases file that cannot be read, or a line
    of it that is not one, is a problem too: half of a list someone wrote is not the list.
    """
    path = config_dir / SPONSORS_FILENAME
    try:
        loaded = SponsorsFile.model_validate(json.loads(path.read_bytes()))
        if loaded.format != FORMAT_VERSION:
            return _empty(f"{path}: format {loaded.format}, expected {FORMAT_VERSION}")
    except FileNotFoundError:
        return _empty(f"{path}: not found; run `boardwatch sponsors build`")
    except (OSError, ValueError, ValidationError) as exc:
        return _empty(f"{path}: {exc}")

    exclusions_path = config_dir / EXCLUSIONS_FILENAME
    try:
        exclusions = _parse_exclusions(exclusions_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        exclusions = frozenset()
    except (OSError, UnicodeDecodeError) as exc:
        return _empty(f"{exclusions_path}: {exc}")

    aliases_path = config_dir / ALIASES_FILENAME
    try:
        aliases = _parse_aliases(aliases_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        aliases = {}
    except (OSError, ValueError) as exc:
        return _empty(f"{aliases_path}: {exc}")
    return SponsorIndex(
        records=dict(loaded.employers),
        exclusions=exclusions,
        problem=None,
        aliases=aliases,
        staffing=frozenset(loaded.staffing),
    )


def _parse_exclusions(text: str) -> frozenset[str]:
    names = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return frozenset(normalize_employer(name) for name in names if name)


def _parse_aliases(text: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        posted, _, filed = (normalize_employer(part) for part in line.partition("="))
        if not posted or not filed:
            raise ValueError(f"line {number} is not `posted name = filed name`")
        aliases[posted] = filed
    return aliases


def _empty(problem: str) -> SponsorIndex:
    return SponsorIndex(records={}, exclusions=frozenset(), problem=problem)
