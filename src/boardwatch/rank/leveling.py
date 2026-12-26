"""Seniority leveling catalog (D-246).

Structurally mirrors `eligibility/catalog.py` and `extract/taxonomy.py`: a bundled YAML with a
`{config_dir}` override that wins, closed vocabularies that raise rather than bucket, and a
content digest so a run's manifest can name the catalog it ran under.

The catalog is UNCACHED on purpose, for the same reason its two siblings are: an override may
appear between calls. Callers load it ONCE per rank and pass the result into the loop —
`role_verdict` is tuned to 0.30s over 19,262 postings, so a per-row load is a real regression.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

import yaml

from boardwatch.core.yamlio import load_bundled

LEVELING_VERSION = 1

SeniorityBand = Literal["entry", "mid", "senior", "staff_plus"]

_BANDS: frozenset[str] = frozenset({"entry", "mid", "senior", "staff_plus"})
# `bound_only` (T369): a shape that is a level ONLY for a company bound to a scheme and is
# ignored for every other ("Software Engineer 5"). `self_describing` would make every unbound
# "Engineer 2" an `uncertain_band`; `ambiguous` never resolves, even when bound.
_GRAMMAR_KINDS: frozenset[str] = frozenset({"self_describing", "ambiguous", "bound_only"})
# Closed vocabulary of grammar NAMES. `seniority_gate` owns the matching regex for each
# and asserts at import that it covers exactly this set, so the catalog can never declare
# a grammar nothing can match -- which would be declared data that silently does nothing.
KNOWN_GRAMMARS: frozenset[str] = frozenset(
    {"level_n", "l_prefix", "e_prefix", "ic_prefix", "t_prefix", "trailing_n"}
)
# YAML 1.1 turns these into bools when unquoted, which would silently become a token.
_YAML_BOOLISH = "unquoted no/yes/on/off/true/false are YAML booleans"


class LevelingError(ValueError):
    """A schema or vocabulary error, message naming the offending value."""


@dataclass(frozen=True)
class LevelScheme:
    name: str
    grammar: str
    levels: Mapping[str, SeniorityBand]


@dataclass(frozen=True)
class FieldTier:
    words: Mapping[str, SeniorityBand]
    roman: Mapping[str, SeniorityBand]
    entry_markers: tuple[str, ...] = ()
    entry_body_markers: tuple[str, ...] = ()
    entry_body_exclusions: tuple[str, ...] = ()
    entry_marker_vetoes: tuple[str, ...] = ()
    #: The `entry_markers` that name the career stage in so many words; `load_leveling` puts them in
    #: `entry_markers` too, so a file lists each phrase once.
    plain_entry_markers: tuple[str, ...] = ()
    #: Body phrases that state who the job is for, which release the judge's level hold (T475).
    entry_statements: tuple[str, ...] = ()
    #: What cancels an `entry_statements` sentence, on top of `entry_body_exclusions`.
    entry_statement_exclusions: tuple[str, ...] = ()
    #: For the job tiers alone (T545). A statement stands beside a line that asks for a year; a hint
    #: and a title give way to it. Kept as text: `listing_gate_key` writes a whole tier as JSON.
    tier_statements: tuple[str, ...] = ()
    tier_hints: tuple[str, ...] = ()
    tier_titles: tuple[str, ...] = ()
    #: What cancels a clause for them, on top of the exclusions of `entry_statements`.
    tier_exclusions: tuple[str, ...] = ()

    def states_entry(self, title: str) -> bool:
        """Whether `title` plainly says the job is for someone starting out ("New Grad", "Junior"),
        which beats a seniority word beside it (T471). A rung ("Engineer I") does not say so:
        "Senior Software Engineer I" is a senior job."""
        return _has_phrase(_spaced(title), self.plain_entry_markers) and not self.has_entry_veto(
            title
        )

    def has_entry_veto(self, title: str) -> bool:
        """Whether `title` names a role no entry marker may lift — an internship is a student
        role, and its "graduate" or "expected graduation date" does not make it a new-grad one."""
        return _has_phrase(_spaced(title), self.entry_marker_vetoes)

    def has_entry_marker(self, title: str) -> bool:
        """Whether `title` states it is entry-level in one of this field's marker phrases."""
        return _has_phrase(_spaced(title), self.entry_markers)

    def has_entry_body_marker(self, body: str) -> bool:
        """Whether a sentence of `body` states the role is entry-level in one of this field's
        body phrases, and that same sentence names none of the exclusions — "0-2 years for
        junior, 5+ for senior" is a posting hiring across levels, not an entry-level one."""
        return self._body_states(body, self.entry_body_markers, self.entry_body_exclusions)

    def asks_for_entry(self, title: str, body: str) -> bool:
        """Whether the ad itself says it takes someone starting out: a plain entry title, or a
        body sentence such as "0 to 4 years of experience". Stricter than
        `has_entry_body_marker`, which also reads "Growth and Early Career" in a list of awards:
        that one orders leads, this one overrules a judge that read the whole ad (T475)."""
        return not self.has_entry_veto(title) and (
            self.states_entry(title)
            or self._body_states(
                body, self.entry_statements,
                self.entry_body_exclusions + self.entry_statement_exclusions,
            )
        )

    def tier_title(self, title: str) -> bool:
        return _any_pattern(self.tier_titles).search(_spaced(title)) is not None

    def tier_clause(self, body: str, patterns: tuple[str, ...]) -> bool:
        """Whether a clause of `body` matches one of `patterns` and names no exclusion."""
        exclusions = (
            self.entry_body_exclusions + self.entry_statement_exclusions + self.tier_exclusions
        )
        found = _any_pattern(patterns)
        return any(
            found.search(clause) is not None and not _has_phrase(clause, exclusions)
            for clause in clauses(body)
        )

    @staticmethod
    def _body_states(body: str, phrases: tuple[str, ...], exclusions: tuple[str, ...]) -> bool:
        # Whole-body screen first: most JDs carry no marker at all, and the ranker scans ~20k.
        return _has_phrase(_spaced(body), phrases) and any(
            _has_phrase(spaced, phrases)
            and not _has_phrase(spaced, exclusions)
            for spaced in map(_spaced, _SENTENCE_BREAK.split(body))
        )


# A sentence ends at a line break (a bullet list is lines), or at `.`, `!` or `?` followed by
# whitespace and a capital — but not after a one- or two-letter word, so "U.S.", "e.g." and
# "Dr." do not cut a sentence from its own exclusion. Not at `;`: "0-2 years for junior; 5+ for
# senior" is one statement, and its exclusion must see both halves.
_SENTENCE_BREAK = re.compile(r"\n+|(?<!\b[^\W\d_])(?<!\b[^\W\d_]{2})[.!?]+(?=\s+[A-Z])")


def clauses(body: str) -> Iterator[str]:
    """The sentences of `body`, each cut at its semicolons, as `_spaced` writes them."""
    for sentence in _SENTENCE_BREAK.split(body):
        for clause in sentence.split(";"):
            yield _spaced(clause)


# Chained `str.replace`, not `str.translate`: translate is ~75x slower over the JD bodies.
_DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015"
# A markdown escape, `\X` — the job-apps lane ships markdown-escaped bodies ("0\-2 years").
_ESCAPE = re.compile(r"\\(.)")


def _spaced(text: str) -> str:
    """`text` casefolded, markdown-unescaped, with every dash read as a space and whitespace
    collapsed, so "0–2 years", "0\\-2 Years" and "Early-Career" match the phrases "0 2 years"
    and "early career"."""
    if "\\" in text:
        text = _ESCAPE.sub(r"\1", text)
    for dash in _DASHES:
        text = text.replace(dash, " ")
    return " ".join(text.casefold().split())


def _has_phrase(spaced: str, phrases: tuple[str, ...]) -> bool:
    # A plain substring test first halves the body screen: it rejects most JDs in C, and the
    # regex then only confirms that a phrase found stands on whole-word boundaries.
    return any(p in spaced for p in phrases) and _alternation(phrases).search(spaced) is not None


@lru_cache(maxsize=16)
def _alternation(phrases: tuple[str, ...]) -> re.Pattern[str]:
    # One compiled pattern per phrase list, case-sensitive over casefolded text (more than
    # twice as fast as IGNORECASE): the ranker screens up to ~20k JD bodies, ~125 MB, per rank.
    return re.compile(rf"\b(?:{'|'.join(map(re.escape, phrases))})\b")


@lru_cache(maxsize=16)
def _any_pattern(patterns: tuple[str, ...]) -> re.Pattern[str]:
    """One pattern that matches where any of `patterns` does. None given, it matches nowhere."""
    return re.compile("|".join(f"(?:{pattern})" for pattern in patterns) or r"(?!)")


@dataclass(frozen=True)
class LevelingCatalog:
    # No `version` field: it could only ever hold `LEVELING_VERSION`, since `load_leveling`
    # refuses any document that disagrees with the constant. A field nothing but its own test
    # can read is a check that cannot fire, and the version that does travel is already inside
    # `digest`, which is what the run identity consumes.
    ambiguous_grammars: frozenset[str]
    self_describing_grammars: frozenset[str]
    bound_only_grammars: frozenset[str]
    schemes: Mapping[str, LevelScheme]
    fields: Mapping[str, FieldTier]
    digest: str


def _document(config_dir: Path) -> Any:
    override = config_dir / "leveling.yaml"
    if override.is_file():
        return yaml.safe_load(override.read_text(encoding="utf-8"))
    return load_bundled((files("boardwatch.rank") / "leveling.yaml").read_text(encoding="utf-8"))


def _band(value: object, where: str) -> SeniorityBand:
    if not isinstance(value, str):
        raise LevelingError(f"{where}: band {value!r} is {type(value).__name__}, not a string. "
                            f"QUOTE it: {_YAML_BOOLISH}")
    if value not in _BANDS:
        raise LevelingError(f"{where}: unknown band {value!r}; known: {', '.join(sorted(_BANDS))}")
    return value  # type: ignore[return-value]


def _key(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise LevelingError(f"{where}: key {value!r} is {type(value).__name__}, not a string. "
                            f"QUOTE it: {_YAML_BOOLISH}")
    return value


def _phrases(value: object, where: str) -> tuple[str, ...]:
    """A phrase list, normalised the way `_spaced` normalises the text it is matched against."""
    if not isinstance(value, list | None):
        raise LevelingError(f"{where}: must be a list of phrases")
    return tuple(_spaced(_key(m, where)) for m in value or [])


def _patterns(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list | None):
        raise LevelingError(f"{where}: must be a list of patterns")
    patterns = tuple(_key(m, where) for m in value or [])
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise LevelingError(f"{where}: {pattern!r} is no pattern: {exc}") from exc
    return patterns


def entry_first_tier(target_band: str | None, tier: FieldTier | None) -> FieldTier | None:
    """The tier whose entry markers earn rank tier 0, or `None` when nothing does: the user is
    not targeting entry-level roles, their field ships no tier, or the tier carries no marker."""
    if target_band != "entry" or tier is None:
        return None
    return tier if tier.entry_markers or tier.entry_body_markers else None


def rank_tier(
    *,
    role: str,
    title: str,
    decided_eligible: bool,
    uncertain: bool,
    entry_tier: FieldTier | None,
    entry_body_marked: bool,
    unread_entry_cleared: bool,
) -> int:
    """Where a posting sorts before its score is read: 0 = entry-marked in-field title or body, or
    a new-grad software title the role gate could not read and the judge cleared (T473,
    `slate_order.unread_entry_title`), 1 = decided `eligible` + in-field, 2 = `uncertain` +
    in-field, 3 = the rest.

    One rule for the ranker and for every list that shows its result (D-688): a list ordered by
    score alone puts a new-grad role below an off-target one the ranker had placed under it.
    `entry_tier` is `entry_first_tier`'s answer; `entry_body_marked` is asked only of a row whose
    title carried no marker.
    """
    in_field = role == "in_field"
    if unread_entry_cleared:
        return 0
    if entry_tier is not None and in_field and not entry_tier.has_entry_veto(title):
        if entry_tier.has_entry_marker(title) or entry_body_marked:
            return 0
    if decided_eligible and in_field:
        return 1
    if uncertain and in_field:
        return 2
    return 3


def field_tier(catalog: LevelingCatalog, field: str | None) -> FieldTier | None:
    """The word tier for the user's field (their role taxonomy's), or `None` when the catalog
    has none for it — the seniority gate then abstains rather than read another field's words
    (DESIGN-T183 S1)."""
    return None if field is None else catalog.fields.get(field)


def load_leveling(config_dir: Path) -> LevelingCatalog:
    raw = _document(config_dir) or {}
    if not isinstance(raw, dict):
        raise LevelingError("leveling.yaml: top level must be a mapping")

    version = raw.get("leveling_version")
    if version != LEVELING_VERSION:
        raise LevelingError(
            f"leveling.yaml: leveling_version {version!r} disagrees with the builtin "
            f"{LEVELING_VERSION}"
        )

    ambiguous: set[str] = set()
    self_describing: set[str] = set()
    bound_only: set[str] = set()
    for name, body in (raw.get("grammars") or {}).items():
        gname = _key(name, "grammars")
        if gname not in KNOWN_GRAMMARS:
            raise LevelingError(
                f"grammar {gname!r} is not a known grammar; known: "
                f"{', '.join(sorted(KNOWN_GRAMMARS))}"
            )
        kind = (body or {}).get("kind")
        if kind not in _GRAMMAR_KINDS:
            raise LevelingError(f"grammar {gname!r}: unknown kind {kind!r}")
        if kind == "ambiguous":
            ambiguous.add(gname)
        elif kind == "bound_only":
            bound_only.add(gname)
        else:
            self_describing.add(gname)

    schemes: dict[str, LevelScheme] = {}
    for name, body in (raw.get("schemes") or {}).items():
        sname = _key(name, "schemes")
        grammar = (body or {}).get("grammar")
        if grammar not in self_describing:
            raise LevelingError(
                f"scheme {sname!r}: grammar {grammar!r} is not a self-describing grammar; "
                f"known: {', '.join(sorted(self_describing))}"
            )
        levels = {
            _key(k, f"scheme {sname!r}"): _band(v, f"scheme {sname!r} level {k!r}")
            for k, v in ((body or {}).get("levels") or {}).items()
        }
        schemes[sname] = LevelScheme(name=sname, grammar=grammar, levels=levels)

    fields: dict[str, FieldTier] = {}
    for name, body in (raw.get("fields") or {}).items():
        fname = _key(name, "fields")
        words = {
            _key(k, f"field {fname!r} words").casefold(): _band(v, f"field {fname!r} word {k!r}")
            for k, v in ((body or {}).get("words") or {}).items()
        }
        roman = {
            _key(k, f"field {fname!r} roman").upper(): _band(v, f"field {fname!r} roman {k!r}")
            for k, v in ((body or {}).get("roman") or {}).items()
        }
        phrases = {
            key: _phrases((body or {}).get(key), f"field {fname!r} {key}")
            for key in (
                "entry_markers", "entry_body_markers", "entry_body_exclusions",
                "entry_marker_vetoes", "plain_entry_markers", "entry_statements",
                "entry_statement_exclusions", "tier_exclusions",
            )
        }
        patterns = {
            key: _patterns((body or {}).get(key), f"field {fname!r} {key}")
            for key in ("tier_statements", "tier_hints", "tier_titles")
        }
        fields[fname] = FieldTier(
            words=words, roman=roman,
            entry_markers=phrases["plain_entry_markers"] + phrases["entry_markers"],
            plain_entry_markers=phrases["plain_entry_markers"],
            entry_body_markers=phrases["entry_body_markers"],
            entry_body_exclusions=phrases["entry_body_exclusions"],
            entry_marker_vetoes=phrases["entry_marker_vetoes"],
            entry_statements=phrases["entry_statements"],
            entry_statement_exclusions=phrases["entry_statement_exclusions"],
            tier_statements=patterns["tier_statements"],
            tier_hints=patterns["tier_hints"],
            tier_titles=patterns["tier_titles"],
            tier_exclusions=phrases["tier_exclusions"],
        )

    # Hash the PARSED document, not the file: the consumer reads the parsed object, so a
    # digest over raw bytes would move on a comment edit and miss a semantic one via override.
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(
        f"{canonical}|leveling_version={LEVELING_VERSION}".encode()
    ).hexdigest()

    return LevelingCatalog(
        ambiguous_grammars=frozenset(ambiguous),
        self_describing_grammars=frozenset(self_describing),
        bound_only_grammars=frozenset(bound_only),
        schemes=schemes,
        fields=fields,
        digest=digest,
    )


def _binding_field(row: Mapping[str, object], label: str) -> str:
    value = row.get(label)
    if not isinstance(value, str) or not value:
        raise LevelingError(
            f"leveling-bindings.yaml: {label} must be a non-empty string, got {value!r}"
        )
    return value


def load_bindings(config_dir: Path) -> dict[tuple[str, str], str]:
    """Company -> scheme, keyed on (provider, slug) — the pair the store and registry agree on.

    User config, never shipped: which companies you watch is yours. Absent file => no bindings
    => every level token abstains and is reported, which is the honest default.
    """
    path = config_dir / "leveling-bindings.yaml"
    if not path.is_file():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise LevelingError("leveling-bindings.yaml: top level must be a mapping")
    rows = raw.get("bindings") or []
    if not isinstance(rows, list):
        raise LevelingError(
            f"leveling-bindings.yaml: `bindings` must be a list, got {type(rows).__name__}"
        )
    out: dict[tuple[str, str], str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise LevelingError(
                f"leveling-bindings.yaml: each binding must be a mapping, got {row!r}"
            )
        # Checked one at a time rather than in a loop so the type narrows for the key below.
        provider = _binding_field(row, "provider")
        slug = _binding_field(row, "slug")
        scheme = _binding_field(row, "scheme")
        out[(provider, slug)] = scheme
    return out


def resolve_schemes(
    catalog: LevelingCatalog, config_dir: Path
) -> tuple[dict[tuple[str, str], LevelScheme], str | None]:
    """Bindings resolved to schemes, plus a warning to print if the file was unusable.

    The fail direction differs from `load_leveling`'s ON PURPOSE, chosen per gate:

    * A broken catalog OVERRIDE raises. The operator deliberately customised it, and silently
      falling back to the bundled catalog would run their machine on data they did not choose.
    * A broken BINDINGS file degrades to no bindings, loudly. Bindings only ever turn an
      abstain into a drop, so losing them can never hide a job — it only shows more. A typo in
      a hand-edited file must not take down the unattended 8 AM run.

    Returns the warning rather than printing it, so the four call sites keep their own console.
    """
    try:
        bindings = load_bindings(config_dir)
    except LevelingError as exc:
        return {}, (
            f"leveling-bindings.yaml is unusable ({exc}); continuing with no company bindings, "
            "so every level token abstains and nothing is dropped for seniority."
        )
    unknown = sorted({name for name in bindings.values() if name not in catalog.schemes})
    schemes = {
        key: catalog.schemes[name] for key, name in bindings.items() if name in catalog.schemes
    }
    warning = (
        f"leveling-bindings.yaml names unknown scheme(s) {', '.join(unknown)}; "
        f"known: {', '.join(sorted(catalog.schemes))}. Those bindings were ignored."
        if unknown
        else None
    )
    return schemes, warning
