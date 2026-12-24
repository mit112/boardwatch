"""Clause- and sentence-bounded requirement detection over ONE immutable posting version.

Matching is never a free substring, so a negation or an alternative cannot sit outside the
matched region unnoticed (spec §4.2). Polarity and a grammatical SUBJECT belong to a
CLAUSE; a qualifying ESCAPE belongs to the POSTING, and one mechanism cannot serve both.
Searching the whole unit was correct while every pattern was clause-scoped and became wrong
the moment patterns moved to sentence scope, because a cue or hedge in ANY clause then
cancelled a requirement in a DIFFERENT one and returned `eligible` with zero rows.

The scopes, all applied per match:

  negation cue (outside)  CLAUSE-scoped. A cue in the span's own clause, outside the span,
                          drops it. A pattern that consumes its own negation survives.
  negation cue (inside)   A cue INSIDE the span that the pattern does not declare it
                          consumes drops it: the cue was hidden in a wildcard gap.
  suppressed_by           DOCUMENT-scoped. "A more specific statement exists somewhere in
                          this posting, so stand down."
  suppressed_by_sentence  UNIT-scoped, unbounded. A same-sentence qualifying escape.
  suppressed_by_predicate Matched AT the span's end: a predicate whose subject is the bar
                          itself ("... experience will be credited", "... may be substituted").
  suppressed_by_unit      CLAUSE-scoped hedge, plus an introducer allowance for a hedge
                          separated from its clause by delimiters only ("Nice to have: ...").
                          A hedge inside a parenthetical that states its own duration bar
                          belongs to THAT bar and reaches nothing outside the aside.
                          On a pattern with a tail hedge, applied (inline and as a heading)
                          only to a bar no abstain waived, as the tail hedge is.
                          A heading's hedge after its first coordinator reaches nothing
                          (T215), and an item that states its own mandate takes none (T216,
                          or as its last word past the bar's clause, T245).
  hedged_by_tail          UNIT-scoped, but only a hedge that is the sentence-final PREDICATE
                          of the bar's own phrase (`_hedged_tail`). Drops the bar, or carries
                          it as the `hedged_as` preferred pattern. Applied only to a bar no
                          abstain waived: an abstaining bar keeps its UNKNOWN row. A bar
                          `hedged_as` a CARRIER is carried on its unit-scoped and heading
                          hedges too, since no preferred wording of its own writes that row
                          (T173); any other `hedged_as` bar is carried on a heading that states
                          a preference, and absorbed by a family row over the same bar (T235).
                          A pattern declaring this but no `suppressed_by_unit` takes a hedge
                          heading's hedge by the introducer allowance ALONE: its clause is
                          never searched, so "(MBA preferred)" beside the bar cannot drop it.
  bounded_above_by        A cue TOUCHING the span (whitespace only between them), before it or
                          after it: the bar's number is a CEILING (`_bounded_above`). Carries
                          the bar as the `bounded_above_as` pattern, `abstained` intact.
  subject_suppressors     CLAUSE-scoped grammatical subject that must PRECEDE the span.
  abstain_by              DOCUMENT-scoped, and does NOT drop: it marks the row undecidable
                          so the resolver renders UNKNOWN. Dropping would return `eligible`
                          by silence, the worst direction.
  abstain_by_sentence     The same abstain, UNIT-scoped. An escape that waives the bar its
                          own sentence states, and reaches no bar in any other sentence.

Every dropping rule only ever removes a detection, so a mistake is toward zero rows rather
than toward a verdict. Zero rows stores `eligible`, which every surface must render as "no
catalogued disqualifier detected" (D-P2-18), never as a clean bill of health.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cache

from boardwatch.eligibility.catalog import PatternSpec, RulesCatalog
from boardwatch.eligibility.literals import ODD_CASE, may_match, never_matches, required_literals

# The (?<!\.[A-Za-z]\.) guard stops a split inside a dotted abbreviation: for "U.S. citizens"
# the three characters before the boundary are ".S." so no split happens, while "AWS.
# Candidates" sees "WS." and splits normally. Without it, "U.S. citizens or permanent
# residents" was two units and the citizen-or-LPR pattern could never match.
_SENTENCE_SPLIT = re.compile(r"(?<!\.[A-Za-z]\.)(?<=[.!?])\s+|\n+|(?:^|\s)[•‣●\-\*]\s+")
_CLAUSE_SPLIT = re.compile(r"[;:,]")

# Where one clause ends and the next begins, for scoping polarity and subject. `or` is
# deliberately NOT here: "We do not require a degree or 5 years of experience." needs the
# `not` to reach the second item, and making `or` a boundary would fabricate a requirement.
# `and` IS here, the accepted trade: it costs a wrong `ineligible` on "...a degree and 5
# years..." (rare, the bad direction) and buys the floor back on "5 years is required, but
# 10 is preferred" (the commonest phrasing, the worst direction).
_CLAUSE_BOUNDARY = re.compile(r"[;:,]|(?<!\w)(?:and|but|while|whereas)(?!\w)", re.IGNORECASE)

_ONLY_DELIMS = re.compile(r"^[\s;:,()\[\]\-–—]*$")
# The same gap may hold one aside that negates the bar, `Preferred (not required): 5 years ...`:
# it restates the hedge, it does not interrupt it.
_NEGATED_ASIDE_GAP = re.compile(
    r"^[\s;:,()\[\]\-–—]*\(\s*not\s+(?:strictly\s+|necessarily\s+)?"
    r"(?:required|mandatory|necessary)\s*\)[\s;:,()\[\]\-–—]*$",
    re.IGNORECASE,
)

# A parenthetical aside, and the shape that makes one a requirement in its own right.
# "0-1 years of professional software development experience (1+ years of internship
# experience desirable)" carries no comma and no conjunction, so the whole sentence is one
# clause and the aside's `desirable` stood the floor down -- the posting then wrote NO
# experience row at all, which is the zero-row shape the keystone calls a monitoring failure.
#
# Bounded to an aside that states its OWN duration, not to asides in general: a bare
# "(preferred)", "(strongly preferred)" or "(nice to have)" IS the sentence's hedge and must
# keep suppressing, because a stated preference read as a hard floor is the worst wrong
# verdict this engine can produce. The duration is what says the aside has a bar of its own
# for the hedge to belong to.
#
# So does an aside that names its OWN head noun (T197): a capitalised product or company word,
# "(AWS preferred)", "(Abbott Instruments Experience is an advantage)", or `experience|background|
# knowledge|skills` after a modifier, "(commercial experience preferred)". Its hedge qualifies that
# noun, and the bar before it stays required. An aside that only restates the hedge -- "(preferred
# only)", "(Preferred Qualification)", "(strongly preferred)" -- names no noun and still hedges the
# bar; so does a lone lowercase word, "(commercial preferred)", which the rule cannot tell from one.
_ASIDE = re.compile(r"\(([^()]*)\)")
# The words that restate a hedge rather than name what it qualifies. Closed: an intensifier, the
# negated bar, a copula, the heading nouns, and the head nouns themselves (a head needs a modifier).
_ASIDE_RESTATES = re.compile(
    r"a|an|the|only|also|very|highly|strongly|much|greatly|especially|but|though|although|not|"
    r"strictly|necessarily|required|mandatory|necessary|is|are|would|will|be|considered|"
    r"qualifications?|requirements?|experience|background|knowledge|skills?",
    re.IGNORECASE,
)
_ASIDE_CAPITALISED = re.compile(r"(?<![\w-])[A-Z][\w/&+.-]*")
_ASIDE_MODIFIED_HEAD = re.compile(
    r"(?<![\w-])([a-z][\w/&+.-]*)\s+(?:experience|background|knowledge|skills?)(?!\w)",
    re.IGNORECASE,
)
# The count every duration guard reads: a digit, or a spelled count from the closed list the years
# patterns read (T193), with its parenthesised digit. A guard that counted digits only let a spelled
# duration through where its digit twin was stopped.
_COUNT_WORDS = (
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty"
).split()
_COUNT = rf"(?:\d|\b(?:{'|'.join(_COUNT_WORDS)})(?:\s*\(\s*\d{{1,2}}\s*\))?)"
_ASIDE_DURATION = re.compile(rf"{_COUNT}\s*\+?\s*(?:years?|yrs?|months?|mos?)\b", re.IGNORECASE)


def _hedge_owned_by_an_aside(
    unit: str, lo: int, hi: int, mlo: int, mhi: int, hedges: tuple[re.Pattern[str], ...]
) -> bool:
    """Does the hedge at [mlo, mhi) belong to a parenthetical aside rather than to the span?

    False whenever the span sits in the same aside: there the hedge is the span's own.
    """
    for aside in _ASIDE.finditer(unit):
        if not (aside.start() <= mlo and mhi <= aside.end()):
            continue
        if aside.start() <= lo and hi <= aside.end():
            return False
        return _ASIDE_DURATION.search(aside.group(1)) is not None or _names_its_own_noun(
            aside.group(1), hedges
        )
    return False


def _names_its_own_noun(aside: str, hedges: tuple[re.Pattern[str], ...]) -> bool:
    """Does the aside, its hedge words set aside, name a head noun of its own?"""
    for rx in hedges:
        aside = rx.sub(" ", aside)
    return any(
        _ASIDE_RESTATES.fullmatch(word.group()) is None
        for word in _ASIDE_CAPITALISED.finditer(aside)
    ) or any(
        _ASIDE_RESTATES.fullmatch(head.group(1)) is None
        for head in _ASIDE_MODIFIED_HEAD.finditer(aside)
    )


# ---------------------------------------------------------------- tail hedge (T170)
#
# "5+ years of experience, not required but preferred." put its hedge in a LATER clause than
# the bar, outside `_clause_bounds`, so the bar kept its required row and rejected a 2-year
# profile. Widening the hedge to the whole sentence is wrong the other way: after a bar, the
# commonest hedge qualifies a SUB-CLAUSE ("..., preferably in public accounting", "..., with a
# focus on RBAC preferred", "(financial services preferred)", "..., 10+ years preferred").
#
# So the test is structural. The hedge must be the sentence-final PREDICATE, and everything
# between the bar and it must be the bar's own COMPLEMENT: one phrase, which does not open with a
# delimiter or a coordinator, holds no clause break, no second duration or requirement marker, no
# adverbial or exemplifying introducer, no adjunct or `with` modifier phrase, no second
# `experience` head, and commas only inside a CLOSED list. The hedge words are the catalog's; the
# words here are closed grammatical classes (delimiters, copulas, coordinators, prepositions).

_TAIL_NEGATED_BAR = r"not\s+(?:strictly\s+|necessarily\s+)?(?:required|mandatory|necessary)"
_TAIL_INTENSITY = r"(?:(?:also|very|highly|strongly|much|greatly|especially)\s+)?"
_TAIL_ASIDE = re.compile(r"\(([^()]*)\)")
# A degree's LENGTH is not a second duration (T202): "a Two-year degree or certificate from an
# accredited two (2) year college, university, or technical school preferred" names the college,
# and the hedge still predicates the bar before it. Singular `year` only, as the adjective is.
_TAIL_DURATION = re.compile(
    rf"{_COUNT}\s*\+?\s*(?:years?|yrs?|months?|mos?)(?!\w)"
    r"(?!(?<=year)[\s-]+(?:college|degree|program|university|diploma|certificate|school)s?\b)",
    re.IGNORECASE,
)
# The complement continues the bar, so it cannot open a new constituent -- unless the bar stopped
# short of its own head (`2+ years of shipping`, `3+ years of experience leading`), where a comma
# or a coordinator continues the same phrase (`, receiving, or manufacturing experience`).
_TAIL_OPENS = re.compile(r"\s*(?:[,;:()\[\]–—-]|(?:and|or|but|&)(?!\w))", re.IGNORECASE)
_TAIL_CONTINUES = re.compile(r"\s*(?:,|(?:and/or|and|or|&)(?!\w))", re.IGNORECASE)
_TAIL_HEAD_END = re.compile(r"(?<!\w)(?:experiences?|years?|yrs?|months?)\W*\Z", re.IGNORECASE)
# A clause break, including a full stop the splitter could not see because no space follows it
# (" .Knowledge on ..."). Case-SENSITIVE, so `.NET`, `Node.js` and `U.S. Government` pass.
_TAIL_BREAK = re.compile(r"[;:()\[\]–—]|\s-\s|(?:\s|(?<=[a-z]{2}))\.(?=[A-Z][a-z])")
_TAIL_MARKER = re.compile(
    r"(?<!\w)(?:required|requirements?|requires?|must|minimum|mandatory|necessary|essential|"
    r"needed)(?!\w)",
    re.IGNORECASE,
)
_TAIL_INTRODUCER = re.compile(
    r"(?<!\w)(?:preferably|ideally|including|includes|such\s+as|e\.g\.|i\.e\.|especially|"
    r"particularly|specifically)(?!\w)",
    re.IGNORECASE,
)
# A comma then a subordinator or a preposition opens an ADJUNCT, and a hedge after it is its own.
_ADJUNCT_WORDS = (
    r"(?:with|plus|along|where|which|who|whose|that|as|while|but|in|within|at|for|on|from|"
    r"across|to|of|through|under|by)(?!\w)"
)
_TAIL_ADJUNCT = re.compile(rf",\s*{_ADJUNCT_WORDS}", re.IGNORECASE)
# The same adjunct opened by an introducer adverb with no comma, AFTER the bar in its own clause:
# "5+ years of experience in a full-cycle closing role ideally from SaaS" hedges SaaS, not the bar,
# and the clause hedge read `ideally` as the bar's (T236, pv 221193 and 19 more store postings).
_ADJUNCT_AFTER_ADVERB = re.compile(rf"\s+{_ADJUNCT_WORDS}", re.IGNORECASE)


def _hedge_opens_an_adjunct(text: str, hi: int, start: int, end: int) -> bool:
    """Is the hedge at [start, end) an introducer adverb after the bar ending at `hi` that opens a
    prepositional adjunct, so that it hedges the adjunct's object and not the bar?"""
    return (
        start >= hi
        and _TAIL_INTRODUCER.fullmatch(text, start, end) is not None
        and _ADJUNCT_AFTER_ADVERB.match(text, end) is not None
    )
_TAIL_NEW_HEAD = re.compile(
    r"(?<!\w)experiences?\s+(?:in|with|of|on|at|using|as|for|across|within)(?!\w)|"
    r"\band\s+(?:a\s+)?poly(?:graph)?\b", re.IGNORECASE
)
# C6's other shape: a BARE `experience`, no preposition glued to it, so `_TAIL_NEW_HEAD` above
# does not see it (`... primary packaging experience is a plus`). It is a second head only when
# it is the object of a WITH-adjunct -- a `with` precedes it -- because a bare `experience` with
# nothing before it is usually the bar's OWN coordinated list closing out (`"...or Project
# Coordinator experience, preferred"`, `"...or equivalent healthcare professional experience is
# preferred"`), never a second requirement. `years`/`months` are not head nouns here: a bare
# `year` with no number names something else ("Two-year degree"); a numbered duration is C3.
# Case-SENSITIVE, like the break guards below: a capitalised `Experience` mid-sentence is a proper
# noun ("Adobe Experience Cloud", pv 232543), not a head noun.
_TAIL_BARE_HEAD = re.compile(r"(?<!\w)experiences?(?!\w)")
# A capitalised determiner mid-sentence is a sentence break lost in extraction. Case-SENSITIVE.
_TAIL_LOST_BREAK = re.compile(r"(?<=[a-z0-9)])\s+(?:Some|The|A|An|Any|All|This|These|Our|Your)\s")
_TAIL_WITH = re.compile(r"(?<!\w)with(?!\w)", re.IGNORECASE)
_TAIL_GERUND = re.compile(r"\w+ing\s+\Z", re.IGNORECASE)
# Even the head's own `with` opens a MODIFIER phrase, not the bar's object, when a quality noun
# and its preposition follow within three words (`with a focus on`, `with a mix of`, `with
# demonstrated expertise in`). A determiner alone is not the test: `experience with a national
# securities exchange` is the bar's object. Searched over the span too, because a scoped span can
# end in its own `with`.
_TAIL_WITH_MODIFIER = re.compile(
    r"(?<!\w)with\s+(?:[\w-]+\s+(?:and\s+)?){0,3}?(?:focus|emphasis|mix|blend|combination|"
    r"expertise|knowledge|exposure|understanding|background|proficiency|familiarity)\s+"
    r"(?:in|on|of|to|with)(?!\w)",
    re.IGNORECASE,
)
# A hedge that is the object complement of `as` (`..., and/or Spark as a plus`) hedges that noun.
_TAIL_AS = re.compile(r"(?<!\w)as\s*\Z", re.IGNORECASE)
_TAIL_HEAD = re.compile(r"(?<!\w)experiences?(?!\w)", re.IGNORECASE)
_TAIL_COORDINATOR = re.compile(r"(?<!\w)(?:and|or|&)(?!\w)", re.IGNORECASE)
_TAIL_OXFORD = re.compile(r"\s*(?:and/or|and|or|&)(?!\w)", re.IGNORECASE)


@cache
def _tail_predicate(hedges: tuple[re.Pattern[str], ...]) -> re.Pattern[str]:
    """The sentence-final predicate over the catalog's hedge words: `, preferred.`,
    ` is highly preferred`, `, not required but preferred.`, ` a plus`, ` (preferred)`,
    ` – Highly preferred`, `; preferred.`. A bare negated bar (`, but not required.`) is the
    `negated` group: it says the bar is not required and states no preference."""
    hedge = "(?:" + "|".join(rx.pattern for rx in hedges) + ")"
    return re.compile(
        r"(?P<pred>\s*[,;:–—-]?\s*(?:"
        r"(?:(?:is|are|would\s+be|will\s+be|(?:is\s+|are\s+)?considered)\s+)?"
        rf"{_TAIL_INTENSITY}(?:an?\s+)?{hedge}"
        rf"(?:\s*,?\s*(?:but|though|although)?\s*{_TAIL_NEGATED_BAR})?"
        rf"|{_TAIL_NEGATED_BAR}\s*,?\s*(?:but|though|although)\s+(?:(?:is|are)\s+)?"
        rf"{_TAIL_INTENSITY}(?:an?\s+)?{hedge}"
        rf"|\(\s*{_TAIL_INTENSITY}{hedge}\s*\)"
        rf"|(?P<negated>(?:(?:but|though|although)\s+)?{_TAIL_NEGATED_BAR})"
        r"))[\s.!?]*\Z",
        re.IGNORECASE,
    )


def _hedged_tail(
    unit: str, lo: int, hi: int, hedges: tuple[re.Pattern[str], ...]
) -> tuple[int, bool] | None:
    """Where the hedge that predicates the WHOLE bar at [lo, hi) ends in `unit`, and whether it
    states a preference (False for a bare negated bar), or None."""
    tail = unit[hi:]
    found = _tail_predicate(hedges).search(tail)
    if found is None:
        return None
    hedged = hi + found.end("pred"), found.group("negated") is None
    bar = unit[lo:hi]
    complement = tail[: found.start()]
    if not complement.strip():
        return hedged
    # A bare aside glued to a word, `Pega(Preferred)`, hedges that word, not the bar.
    if found.group("pred").startswith("(") and complement[-1].isalnum():
        return None
    # The span already crossed into a second noun phrase with its own head.
    if len(_TAIL_HEAD.findall(bar)) > 1:
        return None
    # An aside that is neither a hedge nor a bar is part of the phrase: `Kubernetes (K8s) ...`.
    complement = _TAIL_ASIDE.sub(
        lambda aside: aside.group(0)
        if _TAIL_DURATION.search(aside.group(1)) or any(rx.search(aside.group(1)) for rx in hedges)
        else " " * len(aside.group(0)),
        complement,
    )
    # The bar's span stopped short of its own head, and the complement continues that same list
    # up to one -- the C1 exception's signal, reused by C6 below for the same reason.
    continues_short_bar = (
        _TAIL_CONTINUES.match(complement) is not None and _TAIL_HEAD_END.search(bar) is None
    )
    if _TAIL_OPENS.match(complement) and not continues_short_bar:
        return None
    for guard in (
        _TAIL_BREAK, _TAIL_DURATION, _TAIL_MARKER, _TAIL_INTRODUCER, _TAIL_ADJUNCT,
        _TAIL_NEW_HEAD, _TAIL_LOST_BREAK,
    ):
        if guard.search(complement):
            return None
    # C6: a bare `experience` in the complement is a second head only when it is the object of a
    # WITH-adjunct -- a `with` precedes it, searched over the bar too, so the domain pattern's own
    # `{0,4}` grab swallowing a `with` into ITS span (pv 69669) still counts. The stopped-short
    # exception is unconditional on the FIRST bare `experience` (it is the bar's own whether or
    # not a `with` precedes it); only a FURTHER one, and only after a `with`, is a second head.
    bare_heads = list(_TAIL_BARE_HEAD.finditer(complement))
    if continues_short_bar and bare_heads:
        bare_heads = bare_heads[1:]
    if any(_TAIL_WITH.search(bar + complement[: match.start()]) for match in bare_heads):
        return None
    if any(rx.search(complement) for rx in hedges):
        return None
    # `with` is the bar's own preposition only straight after its head or after a gerund.
    for word in _TAIL_WITH.finditer(complement):
        before = complement[: word.start()]
        if before.strip() and not _TAIL_GERUND.search(bar + before):
            return None
    if _TAIL_WITH_MODIFIER.search(bar + complement) or _TAIL_AS.search(complement):
        return None
    if "," in complement:
        last = complement[complement.rfind(",") + 1 :]
        closed = _TAIL_OXFORD.match(last) is not None or (
            complement.count(",") + bar.count(",") >= 2
            and _TAIL_COORDINATOR.search(last) is not None
        )
        if not closed:
            return None
    return hedged


# The splitter cuts a spaced ASCII hyphen as an inline bullet, so `5+ years of experience - nice
# to have` put its predicate in the NEXT unit, where `– nice to have` keeps it in the bar's own.
_INLINE_DASH = re.compile(r"[ \t]+-[ \t]+")


def _through_inline_dash(text: str, units: list[tuple[int, str]], index: int) -> str:
    """The unit, extended across an inline ` - ` cut to the unit after it on the same line: a raw
    slice of `text` from the unit's own offset, so a position in it maps back unchanged. The tail
    test then reads that unit as it reads anything after `–`: only a bare predicate hedges."""
    offset, unit = units[index]
    if index + 1 < len(units):
        start, following = units[index + 1]
        if _INLINE_DASH.fullmatch(text, offset + len(unit), start):
            return text[offset : start + len(following)]
    return unit


def _bounded_above(
    unit: str, lo: int, hi: int, cues: tuple[re.Pattern[str], ...]
) -> tuple[int, int] | None:
    """The bar at [lo, hi) widened over an upper-bound cue that touches it, or None (T178).

    Touching -- whitespace only between the cue and the span -- is the whole scope: the cue
    qualifies THIS number, so "Less than 2 years of management experience and 5 years of
    experience." keeps its 5-year floor. The cue words and which side each may sit on are the
    catalog's (`years_ceiling`); only the adjacency is decided here.
    """
    for rx in cues:
        for match in rx.finditer(unit):
            if match.end() <= lo and not unit[match.end():lo].strip():
                return match.start(), hi
            if match.start() >= hi and not unit[hi:match.start()].strip():
                return lo, match.end()
    return None


def _hedged_tail_end(
    body_text: str,
    units_by_scope: dict[str, list[tuple[int, str]]],
    pattern: PatternSpec,
    unit: str,
    lo: int,
    hi: int,
    at: Callable[[int], int],
    join: int | None,
    units: list[tuple[int, str]],
    index: int,
) -> tuple[int, bool] | None:
    """Where a tail hedge on the bar at [lo, hi) of `unit` ends in `body_text` (an ABSOLUTE
    offset) and whether it states a preference, or None.

    The predicate is sentence-final, so a CLAUSE-scoped pattern reads it over the sentence that
    holds its clause: "Ability to obtain a Secret clearance, preferred." splits at the comma and
    the clause alone never shows the hedge (T181). A sentence-scoped unit is that sentence
    already; an unjoined one is read across an inline ` - ` cut to the unit after it (T174).
    Reuse the same sentence split as the sentence-scoped patterns.
    """
    if pattern.scope == "sentence" or join is not None:
        text = unit if join is not None else _through_inline_dash(body_text, units, index)
        hedged = _hedged_tail(text, lo, hi, pattern.hedged_by_tail)
        return None if hedged is None else (at(hedged[0]), hedged[1])
    if "sentence" not in units_by_scope:
        units_by_scope["sentence"] = split_units(body_text, "sentence")
    start, stop = at(lo), at(hi)
    for offset, sentence in units_by_scope["sentence"]:
        if offset <= start and stop <= offset + len(sentence):
            hedged = _hedged_tail(sentence, start - offset, stop - offset, pattern.hedged_by_tail)
            return None if hedged is None else (offset + hedged[0], hedged[1])
    return None


@dataclass(frozen=True)
class Detection:
    family: str
    pattern: PatternSpec
    span: tuple[int, int]
    values: dict[str, str]
    # The `abstain_by` text that may waive this requirement, if any. Set means "detected,
    # real, and undecidable", which the resolver renders UNKNOWN. Distinct from a drop: the
    # row survives so it stays visible rather than lost to silence.
    abstained: str | None = None


def jd_locator(detection: Detection) -> dict[str, object]:
    start, end = detection.span
    return {"field": "body_text", "span": [start, end]}


# T233. A spaced ASCII ` - ` between two numbers is a RANGE, not an inline bullet: cut there,
# `5 - 7 years of experience` put `7 years of experience` in a unit of its own, where no lookbehind
# sees the low end, and wrote a 7-year bar. The cut is undone only when the piece before it ends in
# a number (optionally `+`, optionally `months`) that is no label's (`Option 3 - 5 years`), and the
# piece after it opens on a LARGER number that a time unit follows within two words. So a real
# inline bullet keeps its cut: `Python - 5 years`, `10047 - 3+ years`, `Level 7 - 2+ years`.
_RANGE_LOW = re.compile(
    r"(?<![\w.,$])(?<!option\s)(?<!(?<!entry[- ])level\s)(?<!grade\s)(?<!tier\s)(?<!step\s)"
    r"(?<!phase\s)(?<!stage\s)(?P<low>\d{1,2}(?:\.\d{1,2})?)\s*\+?"
    r"(?:\s*(?P<months>months?))?[ \t]*\Z",
    re.IGNORECASE,
)
_RANGE_HIGH = re.compile(
    r"(?P<high>\d{1,2}(?:\.\d{1,2})?)(?![\d.,])\s*\+?\s*(?:[\w'’-]+\s+){0,2}?"
    r"(?P<unit>years?|yrs?|months?)(?!\w)",
    re.IGNORECASE,
)
# The same ` - ` between two DATES is a window, not a bullet: "expected graduation date of
# December 2026 - June 2027" split after `2026`, and neither graduation pattern could see both
# dates in one unit (the en-dash twin never split, which is why only the ASCII form was missed).
# Joined only when the piece before ends in `<month> <year>` and the piece after opens on
# `<month> <year>`, so `Python - 5 years` and a requisition id keep their cut.
_GRAD_LOW = re.compile(
    r"(?i:(?:january|february|march|april|may|june|july|august|september|october|november|"
    r"december|spring|summer|fall|autumn|winter)(?:/[A-Za-z]+)?\s+20\d\d)[ \t]*\Z"
)
_GRAD_HIGH = re.compile(
    r"(?i:(?:january|february|march|april|may|june|july|august|september|october|november|"
    r"december|spring|summer|fall|autumn|winter)(?:/[A-Za-z]+)?\s+20\d\d)(?!\d)"
)


def _range_dash(text: str, before: tuple[int, str], start: int, piece: str) -> bool:
    """Whether the cut between the piece `before` and `piece` (at `start`) is a range's dash."""
    offset, prior = before
    if not _INLINE_DASH.fullmatch(text, offset + len(prior), start):
        return False
    if _GRAD_LOW.search(prior) and _GRAD_HIGH.match(piece):
        return True
    low, high = _RANGE_LOW.search(prior), _RANGE_HIGH.match(piece)
    if low is None or high is None:
        return False
    in_months = high["unit"].lower().startswith("m")
    low_months = float(low["low"]) * (1 if low["months"] or in_months else 12)
    return low_months < float(high["high"]) * (1 if in_months else 12)


def split_units(text: str, scope: str) -> list[tuple[int, str]]:
    """(absolute offset, unit text) pairs. Offsets index into `text` unchanged, because a
    span is persisted as a locator and must stay sliceable from the stored version."""
    pieces: list[tuple[int, str]] = []
    cursor = 0
    for piece in _SENTENCE_SPLIT.split(text):
        if not piece:
            continue
        start = text.find(piece, cursor)
        if start < 0:
            continue
        cursor = start + len(piece)
        if pieces and _range_dash(text, pieces[-1], start, piece):
            pieces[-1] = (pieces[-1][0], text[pieces[-1][0] : cursor])
        else:
            pieces.append((start, piece))
    units: list[tuple[int, str]] = []
    for start, piece in pieces:
        if scope == "sentence":
            units.append((start, piece))
            continue
        inner = 0
        for clause in _CLAUSE_SPLIT.split(piece):
            offset = piece.find(clause, inner)
            if offset < 0:
                continue
            inner = offset + len(clause)
            units.append((start + offset, clause))
    return units


# ---------------------------------------------------------------- heading context (T105)
#
# A heading and its bullets are never in one unit, so no suppressor above can see a hedge or
# an `OR` that a heading line states. This is a SEPARATE channel, bounded three ways and
# carried beside the unit list rather than inside it, so `split_units` stays byte-identical:
#   forward only, from a heading to the next header-like line or EOF (`qualifications_span`'s
#   rule); one level, because the nearest heading is the only one that governs; and it can only
#   drop a detection or mark it undecidable, never create one or decide an abstain.
# The heading vocabulary is shared with tailor/requirement_echo.py and lives here so that
# ENGINE_VERSION covers it.

# A line matching one of the qualifications-section header phrasings the spec names.
# `(?:Basic|Preferred|Minimum)\s+` is optional so "Requirements" and "Basic Qualifications"
# are both recognized by one pattern.
_QUAL_HEADER = re.compile(
    r"^\s*(?:(?:Basic|Preferred|Minimum)\s+)?"
    r"(?:Requirements|Qualifications|What You'?ll Need|Nice to Have|"
    r"You(?:'ll Have| Have)|Must Have)\s*:?\s*$",
    re.IGNORECASE,
)

# The generic "this line reads as SOME section heading" test used only to find where a
# qualifications span ENDS -- deliberately looser than _QUAL_HEADER (which names what a
# qualifications heading specifically says): short, no sentence-ending punctuation.
# Over-matching here only SHRINKS the span, which is the fail-safe direction (less
# corroboration material, never more).
_ANY_HEADER = re.compile(r"^[A-Za-z][A-Za-z /&'-]{0,58}:?$")

# Closed-class "glue" words that make up short, real section headers whose words AFTER
# the first are NOT capitalized ("What you will get", "About the team") -- fix for a
# real false-positive hole: the original end-boundary test required EVERY word
# capitalized, so this common header shape ran the span past it into benefits/perks
# prose. Deliberately NOT extended to open-class nouns: a genuine qualification line
# ("Bachelors degree preferred", "Experience with distributed systems") has real
# content words after the first, none of which are glue, so it is never mistaken for a
# header by this path.
_HEADER_GLUE_WORDS: frozenset[str] = frozenset(
    {"you", "your", "we", "us", "our", "will", "get", "gets", "the", "a", "an", "team"}
)


# The spaced `nice to have`, read as the one word its hyphenated twin is (T235): `Nice to Have /
# Bonus` and `Nice to Have Skills:` failed the capitalisation test on the lowercase `to`, where
# `Nice-to-Have / Bonus` passed it, so the spaced heading governed nothing and its bars read
# required.
_SPACED_NICE_TO_HAVE = re.compile(r"(?<![\w-])nice\s+to\s+haves?(?![\w-])", re.IGNORECASE)


# The closed words a lowercase-`and` heading may be made of (T246): the section nouns, the hedge
# and requiredness words, and the few adjectives that qualify a section noun.
_SECTION_WORD = re.compile(
    r"qualifications?|skills?|requirements?|experiences?|knowledge|abilities|ability|attributes|"
    r"competenc(?:y|ies)|education|expertise|background|certifications?|certificates?|"
    r"licen[cs]es?|licensure|registrations?|credentials?|capabilities|aptitudes|training|"
    r"responsibilities|duties|tasks|benefits|compensation|perks|traits|interests|equivalency|"
    r"preferred|desired|desirable|bonus|nice-to-haves?|required|minimum|basic|mandatory|"
    r"essential|additional|technical|professional|key|core|other|general|specialized|relevant|"
    r"work|job|roles?",
    re.IGNORECASE,
)


def _looks_like_header(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _QUAL_HEADER.match(stripped):
        return True
    stripped = _SPACED_NICE_TO_HAVE.sub(lambda m: "-".join(m.group(0).split()), stripped)
    if not _ANY_HEADER.match(stripped):
        return False
    words = stripped.rstrip(":").split()
    if not words or len(words) > 6 or not words[0][0].isupper():
        return False
    # Path 1: every significant word capitalized (Title-Case/ALL-CAPS headers like
    # "Benefits:", "REQUIREMENTS", "Nice To Have Skills").
    if all(w[0].isupper() for w in words if w[0].isalpha()):
        return True
    # Path 1b (T246): a lowercase `and` between section words, "Preferred Skills and
    # Experience", which governed nothing where "Preferred Skills & Experience" hedged its list.
    # Only when every other word is `_SECTION_WORD` vocabulary: "Design and Build Pipelines" is
    # a skill line, and read as a heading it ended its `Preferred Skills:` section and turned the
    # bars after it required.
    if all(
        w == "and" or (w[0].isupper() and _SECTION_WORD.fullmatch(part) is not None)
        for w in words
        for part in re.split(r"[/&]", w)
        if part
    ):
        return True
    # Path 2: a lowercase-continuation header whose words AFTER the first are all
    # closed-class glue. A genuine qualification line's later words are real content,
    # never glue-only, so this path never swallows one.
    if all(w.lower() in _HEADER_GLUE_WORDS for w in words[1:]):
        return True
    return False


def qualifications_span(body_text: str) -> list[str]:
    """The lines between a qualifications-section header and the next header-like line
    (or EOF). `[]` if no header matches -- the fail-safe silent-miss case: corroboration
    below can never fire against an empty span, so a JD with no recognizable header
    structure simply cannot trigger requirement-echo, never a false positive."""
    lines = body_text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if _QUAL_HEADER.match(line.strip()):
            start = i + 1
            break
    if start is None:
        return []
    span: list[str] = []
    for line in lines[start:]:
        if _looks_like_header(line):
            break
        span.append(line)
    return span


def _on_heading_line(
    text: str,
    offset: int,
    unit: str,
    line_headings: dict[int, tuple[bool, str | None]] | None = None,
    sublabel_open: bool = False,
) -> tuple[bool, int, int]:
    """Whether the unit at `offset` is a heading, where its line starts, and which heading it
    is: a heading LINE may hold several units and the first governs, so it is keyed on the line;
    a heading ITEM is its own unit, so two on one line are two headings.

    A line that is only `OR` passes `_looks_like_header` as one capitalised word, and read as
    a heading it would govern the arm after it and split the alternative in two.

    A list item (a line, or a unit after an inline bullet) that opens with a heading label is
    one too: `Requirements: • 8 years of experience.` and `• Requirements: • 8 years ...` on
    one line, or `Requirements: 8 years of experience.` after plain lines. The whole line does
    not read as a heading, and missing it would leave an earlier `Nice to have:` governing a
    genuine bar.
    """
    start = text.rfind("\n", 0, offset) + 1
    # A flattened JD can have thousands of units on one line. Only the line test
    # is shared. Each inline bullet still gets its own label check below. BOTH the
    # heading verdict and the classifier kind are cached per line start on the first
    # unit of the line -- recomputing either per unit made a flattened line quadratic.
    kind: str | None = None
    if line_headings is not None and start in line_headings:
        heading, kind = line_headings[start]
    else:
        end = text.find("\n", offset)
        line = text[start : len(text) if end < 0 else end]
        # T413 A: a bare sub-label is not a heading for reach purposes -- it names what the
        # list under the governing heading is about, and must not end that reach. The
        # first-line-only bound is enforced in `governing_headings`.
        heading = (
            _looks_like_header(line) and not _or_only(line) and not _is_bare_sublabel(text, start)
        )
        # The shared classifier (T413 follow-up): a preference or terminator heading is
        # a heading even when decorated, and a bare sub-label is NEVER a heading here --
        # and neither may fall through to the leading-label fallback below, which is
        # what resurrected `Education:` as a heading (the colon hole) and let a
        # decorated `**Required Qualifications:**` pass under an earlier preference.
        kind = _classify_heading_line(line)
        if kind in ("preference", "terminator"):
            heading = True
        elif kind == "sublabel":
            heading = False
        if line_headings is not None:
            line_headings[start] = (heading, kind)
    if kind == "sublabel" and sublabel_open:
        # No leading-label fallback for a bare sub-label line WHILE the first-line
        # exemption is open: it names what the governing list is about and must not end
        # that reach, colon or not (the colon hole). Once the exemption has CLOSED the
        # base path runs exactly (C3): `Experience:` past its bound ends the reach by
        # the leading-label fallback, as on main.
        return False, start, offset
    if heading:
        return True, start, start
    if text[start:offset].strip() and not _opens_item(text, offset):
        return False, start, offset
    item = unit[_BULLET_LEAD.match(unit).end() :]  # type: ignore[union-attr]
    label = _LEADING_LABEL.match(item)
    if label is None:
        return False, start, offset
    # A label ALONE is read by the generic test. A label ahead of content must name a
    # qualification section: `Experience: 5 years ...` is a field inside the list, and read as
    # a heading it would reset an earlier `Nice to have:` and restore the bar it hedged.
    reads = _QUAL_HEADER.match if item[label.end() :].strip() else _looks_like_header
    return bool(reads(label.group(0))), start, offset


# A list item that opens with its own heading label, alone (`Requirements:` before an inline
# bullet) or ahead of its content (`Requirements: 8 years of experience.`). Either way it ends an
# earlier heading's reach; with content after it, it cannot hedge what follows, because the hedge
# test admits delimiters only between a heading and the clause it governs.
_LEADING_LABEL = re.compile(r"[^:\n]{1,60}:")

# A HEDGE heading whose hedge is followed by a section noun: `Preferred Qualifications:`,
# `Desired Skills:`. Replayed through the introducer as the full label, the noun is not a
# delimiter, so the hedge could never reach a bullet, and these are the commonest hedge headings
# there are. Closed on both words, anchored at both ends, so `Required and Preferred
# Qualifications:` and `Minimum Qualifications:` are not hedges. The hedge before the heading's
# first coordinator governs the whole heading (T219, the other half of T215's positional rule), so
# the nouns may be a coordinated list of the same closed nouns: `PREFERRED SKILLS AND EXPERIENCE:`
# and `Preferred Skills & Experience:` read as `Preferred:`, where with the colon the hedge could
# reach no bullet at all. `Preferred Candidates Must Have:` names no section noun, and `Preferred
# Qualifications & Required Skills:` a part that is not one, so both stay as they are. No comma:
# a heading with one is never a heading to `_looks_like_header`. Once `Preferred Education and
# Experience` is a heading at all (T246) it must hedge, or it ENDS an earlier hedge heading's reach
# and its own bars read required; so the nouns hold the section nouns those headings name, and a
# part may open with `technical`/`professional` (`Preferred Technical and Professional Experience`).
_HEDGE_HEADING_NOUN = (
    r"(?:(?:technical|professional)\s+(?:and\s+)?)*"
    r"(?:qualifications?|skill[\s-]?sets?|skills?|requirements?|experiences?|knowledge|abilities|"
    r"attributes|competencies|education|expertise|background|certifications?|capabilities|"
    r"aptitudes|training)"
)
_HEDGE_HEADING = re.compile(
    r"^[\s•‣●\-\*]*(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]have)"
    rf"(?=(?:\s+{_HEDGE_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_HEDGE_HEADING_NOUN})*)?"
    r"\s*:?\s*$)",
    re.IGNORECASE,
)


# A label opening a list item (`- Experience: 5 years ...`, `Specialist: 2 - 5 years ...`,
# `Extensive Experience: 12+ years ...`, `Level 2: ...`). It names what the bar is about or which
# level it belongs to, not how binding it is, so a hedge heading reads through it; kept out of the
# hedge's introducer, it would break the delimiters-only chain and restore the bar (T241a: only
# the closed field nouns were read through, and 49 store postings kept a required bar behind any
# other label). A label that states how binding the bar is, or a notice, is never read through:
# `- Required: 5 years ...`, `Experience requirement: Minimum 5 years`, `Prerequisite: ...`,
# `Note: ...`.
_ITEM_LABEL = re.compile(r"(?!\d)[\w'’&/().+-]+(?:[ \t]+[\w'’&/().+-]+){0,5}[ \t]*:\s*")
_LABEL_BINDS = re.compile(
    r"(?<!\w)(?:required|requirements?|requires?|must|mandatory|minimum|essential|necessary|"
    r"needed|non-?negotiables?|prerequisites?|pre-requisites?|compulsory|note|"
    r"important|please|basic)(?!\w)",
    re.IGNORECASE,
)


def _item_start(unit: str) -> int:
    """Where a governed item's own text starts: past its bullet and any label it reads through."""
    lead = _BULLET_LEAD.match(unit).end()  # type: ignore[union-attr]
    label = _ITEM_LABEL.match(unit, lead)
    if label is None or _LABEL_BINDS.search(label.group()):
        return lead
    return label.end()


# --- The shared heading classifier (T413 follow-up) -------------------------
#
# ONE classification per physical line, consumed by both heading consumers
# (`_on_heading_line` for reach and `_heading_reading` for the hedge machinery), so a
# heading cannot end a hedge in one place and supply one in another. "preference" starts
# a preference section, "terminator" ends any earlier preference without granting one
# (binding or mixed), "sublabel" is a bare section noun that names what the list under
# the governing heading is about, and None is ordinary content (today's fallback,
# unchanged). `_looks_like_header`, `_QUAL_HEADER` and `_ANY_HEADER` are NOT touched:
# `qualifications_span` still reads the raw line exactly as before.
#
# The presentation envelope is closed and parsed on ONE physical line, in order:
# leading horizontal whitespace; at most one bullet (`-`, `*`, `•`, `‣`, `●`) followed
# by horizontal whitespace -- but `**`/`__` is emphasis, never a bullet, so the bullet
# step is skipped when the line opens with `**` or `__`; at most one prefix (`✅`/`📌`
# optionally followed by U+FE0F and REQUIRED horizontal whitespace, or 1-6 `#` +
# whitespace, or `>` + whitespace); optional BALANCED whole-label emphasis
# (`**...**` or `__...__`); the inner phrase; an optional single colon inside OR
# outside the emphasis; trailing horizontal whitespace; end. Anything else that starts
# with decoration (unbalanced `**`, `✅Preferred` with no space, another emoji, a
# mid-line marker) returns None and falls back to today's path byte for byte.
# (The envelope is parsed step by step in `_strip_heading_envelope` below, not by one
# regex: "the colon is inside or outside the emphasis, and nothing follows the closing
# delimiter but an optional colon and whitespace" is not expressible without letting
# the inner phrase swallow the closing delimiter.)
# Whole words that say "preferred" / "mandatory" inside a heading phrase. `Requirements`
# is deliberately NOT a mandatory word: `Bonus / Requirements` (H58) hedges today and must
# keep hedging. A mandatory word negated (`not required`, `non-required`) is no veto.
# `recommended` joins the preference words HERE ONLY (T413 follow-up (b)): heading
# position, through the classifier. It is never added to `_HEDGE_HEADING`, the tail
# vocabulary or item text.
_PREF_WORD = re.compile(
    r"(?:(?<![\w-])|(?<=__))(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?|recommended)(?![\w-])",
    re.IGNORECASE,
)
# T428: `Ideally, you'll also have:`, the one sentence-shaped heading read as a preference. Closed
# on the whole line: `Ideally 3 years of ...` and `Ideally located in ...` are content.
_IDEALLY_HEADING = re.compile(
    r"ideally,?\s+you(?:['’](?:ll|d)|\s+will|\s+would)?\s+(?:also\s+)?(?:have|bring)"
    r"(?:\s+\(preferred\s+qualifications\))?",
    re.IGNORECASE,
)
_IDEALLY = re.compile(r"ideally", re.IGNORECASE)
# `You'll go above and beyond our minimum requirements if you...`: the list under it is extra. It
# holds no hedge word a family reads, so `_heading_reading` gives it as `Preferred:`.
_BEYOND_HEADING = re.compile(
    r"you\s*(?:['’]ll|will)\s+go\s+above\s+and\s+beyond\s+our\s+minimum\s+"
    r"(?:requirements|qualifications)\s+if\s+you(?:\s+(?:have|possess)(?:\s+an?)?)?\s*(?:\.{2,3}|…)?",
    re.IGNORECASE,
)
# T433: the sentence-case twin of `Preferred Background`, which the header test rejects for its
# lowercase noun (Databento, 16 postings). Closed on the whole line and on ONE noun, on purpose:
# `Desired skills` / `Preferred experience` read the same way, but a preference that is read as a
# heading reaches past any later binding heading the reader does not know, and two of the first
# eight such postings lost a real bar that way.
# `Preferred skills and experience` stays content (H104).
_SENTENCE_PREFERENCE_HEADING = re.compile(
    r"(?:preferred|desired|desirable)\s+background", re.IGNORECASE
)
# T433: `What you'll need:` and sentence-case `Required skills` open the employer's bar, so they END
# a preferred list. The header test rejects them for their lowercase words, and the preference above
# them then reached past them and hedged real bars. Closed on the whole line.
_NEED_HEADING = re.compile(
    r"what\s+you(?:['\u2019]ll|\s+will)?\s+need"
    r"(?:\s+to\s+(?:succeed|have|bring|be\s+successful))?|"
    rf"(?:required|mandatory|must[\s-]have)\s+{_HEDGE_HEADING_NOUN}"
    rf"(?:\s*(?:,|/|&|and)\s*{_HEDGE_HEADING_NOUN})*",
    re.IGNORECASE,
)
# `Preferred Education, Experience, & Skills`: a comma list of the closed section nouns. The header
# test never reads a line with a comma, so both the preference and the binding form are read here:
# without the binding one, `Required Knowledge, Skills, and Abilities` would not end a preference.
_COMMA_HEADING = re.compile(
    rf"(?:(?P<preference>preferred|desired|desirable)|required|minimum|basic)\s+{_HEDGE_HEADING_NOUN}"
    rf"(?:\s*,\s*{_HEDGE_HEADING_NOUN})+(?:\s*,?\s*(?:&|and)\s*{_HEDGE_HEADING_NOUN})?",
    re.IGNORECASE,
)
# The whole-word `recommended` an accepted preference heading may carry, for the mixed
# veto's tie-break and the postpositive/aligned forms below. The boundary admits the
# word right after a `**`/`__` delimiter too: an underscore is a word char, so a plain
# `(?<![\w-])` lookbehind never fires on `__Recommended`, and the alias and the
# reduction would both miss it (B04).
_RECOMMENDED_WORD = re.compile(
    r"(?:(?<![\w-])|(?<=\*\*)|(?<=__))recommended(?![\w-])", re.IGNORECASE
)
_MANDATORY_WORD = re.compile(
    r"(?<![\w-])(?:required|mandatory|minimum|basic|essential|must[\s-]haves?)(?![\w-])",
    re.IGNORECASE,
)
_MANDATORY_NEGATED_PREFIX = re.compile(r"(?i)(?:not|non-?)\s*$")
# C2's fall-through binding words beyond `_LABEL_BINDS`: the `must have` forms and the
# bare section nouns `Requirements`/`Qualifications` themselves.
_BINDING_WORD_FALLTHROUGH = re.compile(
    r"(?<![\w-])(?:must[\s-]haves?|requirements?|qualifications?)(?![\w-])", re.IGNORECASE
)
# The catalog hedge words a C2 fall-through heading must not carry (`we prefer` in
# `Qualifications We Prefer`, fix4): the heading keeps today's reading when one is
# present, exactly as `_PREF_WORD` above guards the closed hedge forms.
_CATALOG_HEDGE_WORD = re.compile(
    r"(?<![\w-])(?:we\s+(?:would\s+)?prefer|preferably|ideally|preference\s+for)(?![\w-])",
    re.IGNORECASE,
)
# The binding twin of `_HEDGE_HEADING`: a mandatory word alone, or ahead of the same
# coordinated closed nouns `_HEDGE_HEADING_NOUN` admits, spelled out here because
# `_HEDGE_HEADING_NOUN` itself carries a leading `(?:technical|professional)\s+` group
# that would eat the noun it is supposed to follow.
_BINDING_HEADING_NOUN = (
    r"(?:(?:technical|professional)\s+(?:and\s+)?)*"
    r"(?:qualifications?|skills?|requirements?|experiences?|knowledge|abilities|attributes|"
    r"competencies|education|expertise|background|certifications?|capabilities|aptitudes|training)"
)
_BINDING_HEADING = re.compile(
    r"^(?:(?:required|minimum|basic|mandatory|essential)"
    rf"(?:\s+{_BINDING_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_BINDING_HEADING_NOUN})*)?"
    r"|must[\s-]haves?)\s*$",
    re.IGNORECASE,
)
# A closed noun phrase ending in a hedge word -- T215's postpositive form,
# `Qualifications/Education Desired` (H34). The nouns ahead of the hedge are the closed
# section nouns plus their coordinators, case-insensitively as `_HEDGE_HEADING` reads.
_POSTPOSITIVE_HEADING = re.compile(
    rf"^(?:{_HEDGE_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+|,?\s*){_HEDGE_HEADING_NOUN})*)"
    r"\s+(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?)\s*$",
    re.IGNORECASE,
)
# The `recommended` twins of `_HEDGE_HEADING` and `_POSTPOSITIVE_HEADING` (T413
# follow-up (b)): `Recommended` alone or ahead of the same coordinated closed nouns,
# an all-preference coordination with Recommended on either side, and a closed noun
# phrase ending in `Recommended` (`Education & Experience Recommended:`). The nouns
# are spelled out as `_BINDING_HEADING_NOUN` because `_HEDGE_HEADING_NOUN`'s leading
# `(?:technical|professional)\s+` group would eat the first noun. A neutral noun ahead
# of a `Recommended` part of its own (`Education & Recommended Qualifications`, T215)
# matches none of these: the postpositive form ends the heading at the hedge word, and
# the aligned forms open with it or coordinate only preference words.
_RECOMMENDED_HEADING = re.compile(
    r"^(?:recommended"
    rf"(?:\s+{_BINDING_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_BINDING_HEADING_NOUN})*)?"
    r"|(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?)\s*(?:[&/+]\s*|\s+and\s+)\s*recommended"
    rf"(?:\s+{_BINDING_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_BINDING_HEADING_NOUN})*)?"
    r"|recommended\s*(?:[&/+]\s*|\s+and\s+)\s*(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?)"
    rf"(?:\s+{_BINDING_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_BINDING_HEADING_NOUN})*)?)"
    r"\s*$",
    re.IGNORECASE,
)
_RECOMMENDED_POSTPOSITIVE = re.compile(
    rf"^(?:{_BINDING_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+|,?\s*){_BINDING_HEADING_NOUN})*)"
    r"\s+recommended\s*$",
    re.IGNORECASE,
)
# The bare mixed pairs the header test rejects for their uncased `and`
# (`Required and Recommended`, `Recommended and Required`, B11/B12): two category
# words and nothing else. Closed so the veto above can fire on them without opening
# the gate to item content lines.
_MIXED_PAIR = re.compile(
    r"^(?:(?:required|mandatory|minimum|basic|essential|must[\s-]haves?)"
    r"\s*(?:[&/+]|\s+and\s+)\s*(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?|recommended)"
    r"|(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]haves?|recommended)"
    r"\s*(?:[&/+]|\s+and\s+)\s*(?:required|mandatory|minimum|basic|essential|must[\s-]haves?))\s*$",
    re.IGNORECASE,
)
# The bare closed noun heading `Requirements` (and `Qualifications`): a terminator twin
# of `_QUAL_HEADER`'s bare forms, read on the inner phrase. `_QUAL_HEADER` does not match
# them bare ("Requirements" alone is a `_looks_like_header` heading, never a `_QUAL_HEADER`
# match), and `_BINDING_HEADING` needs an adjective ahead of the noun, so without this
# `✅ Required Qualifications` and `Bonus / Requirements` stay None here. `Bonus /
# Requirements` (H58) still hedges: `_HEDGE_HEADING` matches it first.
_BARE_NOUN_HEADING = re.compile(r"^(?:requirements?|qualifications?)\s*$", re.IGNORECASE)


def _strip_heading_envelope(line: str) -> str | None:
    """The inner phrase of a line under the closed envelope grammar, colon removed,
    or None when the line does not fit the envelope (unbalanced emphasis, a mid-line
    marker, an unapproved emoji, a missing separator)."""
    text = line.rstrip("\r")
    pos = 0
    # Leading horizontal whitespace.
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    # At most one bullet, unless `**`/`__` opens emphasis instead.
    if pos < len(text) and text[pos] in "-*•‣●" and not text.startswith(("**", "__"), pos):
        start = pos
        pos += 1
        if pos >= len(text) or text[pos] not in " \t":
            return None
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        _ = start
    # At most one presentation prefix.
    if text.startswith(("✅", "📌"), pos):
        pos += 1
        if pos < len(text) and text[pos] == "\ufe0f":
            pos += 1
        if pos >= len(text) or text[pos] not in " \t":
            return None
        while pos < len(text) and text[pos] in " \t":
            pos += 1
    elif pos < len(text) and text[pos] == "#":
        start = pos
        while pos < len(text) and text[pos] == "#" and pos - start < 6:
            pos += 1
        if pos >= len(text) or text[pos] not in " \t":
            return None
        while pos < len(text) and text[pos] in " \t":
            pos += 1
    elif pos < len(text) and text[pos] == ">":
        pos += 1
        if pos >= len(text) or text[pos] not in " \t":
            return None
        while pos < len(text) and text[pos] in " \t":
            pos += 1
    # Optional balanced whole-label emphasis; an optional single colon inside or
    # outside it (K1: at most ONE colon in total -- inside XOR outside, never both --
    # and the inner phrase must not still end with `:` after the one strip);
    # trailing horizontal whitespace; end.
    rest = text[pos:]
    if rest.startswith(("**", "__")):
        delim = rest[:2]
        close = rest.rfind(delim)
        if close < 2:
            return None
        inner = rest[2:close]
        tail = rest[close + 2:]
        colons = 0
        if tail.startswith(":"):
            colons += 1
            tail = tail[1:]
        if tail.strip(" \t"):
            return None
        if inner.endswith(":"):
            colons += 1
            inner = inner[:-1]
        if colons > 1 or inner.endswith(":"):
            return None
        return inner.strip(" \t")
    inner = rest.strip(" \t")
    if inner.endswith(":"):
        inner = inner[:-1].rstrip(" \t")
    if inner.endswith(":"):
        return None
    return inner


def _as_preferred(match: re.Match[str]) -> str:
    """`recommended` as the `preferred` of the same case, so the header test reads a Recommended
    heading under exactly the capitalisation rules a Preferred one meets (`recommended skills`
    stays content, as `preferred skills` does)."""
    word = match.group(0)
    if word.isupper():
        return "PREFERRED"
    return "Preferred" if word[0].isupper() else "preferred"


# A Title Case label of up to eight words joined by spaces, `, / & +` or a lowercase `and`/`or`
# (`Must Have Skills and Experience`, `Required, Preferred and Bonus Skills`). The header test
# rejects these for their lowercase `and` or their comma, so it is the gate for the TERMINATOR
# kinds only: ending a preference is the fail-safe direction, and every word but a coordinator
# must be capitalised, so a sentence-case requirement line never matches.
_TITLE_PHRASE = re.compile(
    r"[A-Z][\w'’-]*(?:(?:\s*[,/&+]\s*|\s+)(?:(?:and|or)\s+)?[A-Z][\w'’-]*){0,7}"
)


def _classify_heading_line(line: str) -> str | None:
    """Classify ONE physical heading line: "preference", "terminator", "sublabel", or None.

    Pure in the line text. An OR-only line is no heading at all. Everything that fits
    the closed envelope is read on its inner phrase; anything that starts with
    decoration but does not fit returns None and falls back to today's path unchanged.
    """
    if _or_only(line):
        return None
    inner = _strip_heading_envelope(line)
    if inner is None:
        return None
    if not inner:
        return None
    # A bare sub-label first: `Education:` under `Preferred Qualifications` names what
    # the governed list is about. It is the ONLY kind that needs no header-like reading,
    # because `_BARE_SUBLABEL` is already closed and case-insensitive as today -- and it
    # must win over the leading-label fallback that used to resurrect it (the colon hole).
    if _BARE_SUBLABEL.match(inner) is not None and _LABEL_BINDS.search(inner) is None:
        return "sublabel"
    if (
        _IDEALLY_HEADING.fullmatch(inner)
        or _BEYOND_HEADING.fullmatch(inner)
        or _SENTENCE_PREFERENCE_HEADING.fullmatch(inner)
    ):
        return "preference"
    if _NEED_HEADING.fullmatch(inner) is not None:
        return "terminator"
    if (listed := _COMMA_HEADING.fullmatch(inner)) is not None:
        return "preference" if listed["preference"] else "terminator"
    # MIXED before preference, in either order: a heading that names both a preference
    # and an explicit mandatory category grants nothing. `Requirements` alone is no
    # mandatory word, so `Bonus / Requirements` (H58) still hedges below. A negated
    # preference (`Not Recommended Qualifications`, B18) is no preference either: it
    # falls through every grammar below in any case, and the veto must not fire on it.
    # The veto runs before the header gate, so `Required and Recommended` and
    # `Recommended and Required` (B11/B12, uncased `and` and all) still terminate;
    # every other kind still needs the header reading below, so the capitalisation
    # rules are unchanged (`### Preferred skills and experience`, H104, stays content).
    # The header gate for the veto and the preference grammars (C1/K2): the raw phrase,
    # the same phrase with `recommended` read as `preferred` (C1 -- so
    # `Required and Recommended Qualifications` gates exactly like its Preferred twin),
    # and either of those with each `+` read as `&` (K2 -- `_ANY_HEADER` has no `+`, so
    # `Preferred + Required Qualifications` gates like its `&` twin). Helper inline so
    # every gate below reads the same three ways.
    def _header_reading(phrase: str) -> bool:
        return (
            _looks_like_header(phrase)
            or _looks_like_header(_RECOMMENDED_WORD.sub(_as_preferred, phrase))
            or _looks_like_header(phrase.replace("+", "&"))
            or _looks_like_header(_RECOMMENDED_WORD.sub(_as_preferred, phrase).replace("+", "&"))
        )

    pref_hit = _PREF_WORD.search(inner)
    if pref_hit is not None and not _MANDATORY_NEGATED_PREFIX.search(
        inner[: pref_hit.start()].rstrip()
    ):
        for hit in _MANDATORY_WORD.finditer(inner):
            before = inner[: hit.start()].rstrip()
            if _MANDATORY_NEGATED_PREFIX.search(before) is None and (
                _header_reading(inner)
                or _MIXED_PAIR.match(inner) is not None
                or _TITLE_PHRASE.fullmatch(inner) is not None
            ):
                return "terminator"
    # Every other kind requires the inner phrase to read as a header today, so the
    # capitalisation rules are unchanged: `### Preferred skills and experience` (H104,
    # sentence case) stays content, and undecorated lines only change at the colon hole.
    # The `and`-coordinated forms the header test rejects for its uncased `and`
    # (`Recommended Skills and Experience`, B05: `Recommended` is no `_SECTION_WORD`) pass
    # when a Recommended grammar matches AND the line read with `Preferred` in its place
    # passes the header test, so the capitalisation rules are a Preferred heading's.
    header = _header_reading(inner)
    if not header and _TITLE_PHRASE.fullmatch(inner) is None:
        return None
    # PREFERENCE: the closed hedge grammar, a closed noun phrase ending in a hedge
    # word (T215's postpositive form), or a `recommended` heading (T413 follow-up (b)).
    if header and (
        _HEDGE_HEADING.match(inner) is not None
        or _POSTPOSITIVE_HEADING.match(inner) is not None
        or _RECOMMENDED_HEADING.match(inner) is not None
        or _RECOMMENDED_POSTPOSITIVE.match(inner) is not None
    ):
        return "preference"
    # BINDING: the explicit qualification-header forms, or a mandatory word ahead of the
    # same coordinated closed nouns, or a bare closed noun heading.
    if _QUAL_HEADER.match(inner) is not None:
        return "terminator"
    if _BINDING_HEADING.match(inner) is not None:
        return "terminator"
    if _BARE_NOUN_HEADING.match(inner) is not None:
        return "terminator"
    # C2 fall-through (closed and fail-safe): a decorated binding heading outside the
    # grammars above (`**Must Have Skills:**`, `## Requirements & Qualifications`) still
    # terminates. The inner phrase must pass the header test or `_TITLE_PHRASE`
    # (`**Must Have Skills and Experience:**`), and (so `## Python`,
    # `✅ Compensation`, `> Python`, `## Foo`, `✅ Payroll` stay content -- A10-A14),
    # carry a binding word, and carry NO preference word: the grammars above claim the
    # closed preference forms, and a hedge-labelled heading the grammars do not claim
    # (`Bonus / Requirements` H58, `Qualifications We Prefer` fix4) keeps today's
    # reading exactly.
    if (
        _PREF_WORD.search(inner) is None
        and _CATALOG_HEDGE_WORD.search(inner) is None
        and re.match(r"(?:not|non-?)\s", inner, re.IGNORECASE) is None
        and (
            _LABEL_BINDS.search(inner) is not None
            or _BINDING_WORD_FALLTHROUGH.search(inner) is not None
        )
    ):
        return "terminator"
    return None


def _heading_text(head: str) -> str:
    """The heading as its hedge reads: `Preferred Qualifications:` -> `Preferred:`.

    ALWAYS a prefix of the heading (`head[:k] + ":"`), bullet included, never a rewrite:
    `_views` keeps the heading unit's original offset and maps positions in the returned
    form back onto the stored body, so dropping the bullet the splitter left on the unit
    (`* Preferred Qualifications:` -> `Preferred:`) shifted every span that crossed it.
    Every family's own hedge vocabulary then decides, exactly as it does for
    `Preferred: 5 years`.
    """
    # An opening `**`/`__` is emphasis, never a bullet (T413 follow-up, A27): reduced as one,
    # `**Preferred Qualifications:` hedged its list. A decorated preference heading is read
    # by `_heading_reading` from its classified line instead.
    if head.lstrip(" \t").startswith(("**", "__")):
        return head
    match = _HEDGE_HEADING.match(head)
    if match is not None:
        return f"{head[: match.end()]}:"
    # A heading unit on its own list line keeps its bullet (`* Preferred
    # Qualifications:`): the reduction slices from the heading's own start, bullet
    # included (`* Preferred:`), so it stays a prefix -- and fires only when what
    # follows the bullet is itself a hedge heading.
    lead = _BULLET_LEAD.match(head)
    if lead is not None and lead.end() < len(head):
        rest = _HEDGE_HEADING.match(head[lead.end() :])
        if rest is not None:
            return f"{head[: lead.end() + rest.end()]}:"
    return head


# The coordinators that join a heading's parts (T215).
_HEADING_COORDINATOR = re.compile(r"&|/|,|\+|(?<!\w)and(?!\w)", re.IGNORECASE)


def _muted_heading(heading: str, hedges: tuple[re.Pattern[str], ...]) -> tuple[int, int] | None:
    """Where in a heading a hedge governs nothing: from its first coordinator on (T215).

    A hedge before every coordinator modifies the whole list, `Preferred Skills & Experience`; one
    after a coordinator names only its own part, and `Education & Preferred Qualifications` heads a
    list that holds the degree and marks its preferences inline, so a bar under it with no hedge of
    its own is required. A hedge that ENDS the heading after a noun of its own part is postpositive
    over the whole list, `Qualifications/Education Desired`, and still governs; one that is its part
    alone, `Required / Preferred`, does not.
    """
    coordinators = list(_HEADING_COORDINATOR.finditer(heading))
    if not coordinators:
        return None
    end = len(heading)
    for rx in hedges:
        for match in rx.finditer(heading):
            if not heading[match.end():].strip(" \t:") and heading[
                coordinators[-1].end():match.start()
            ].strip():
                end = min(end, match.start())
    return coordinators[0].start(), end


# A bare sub-label (T413 A): a line that is ONLY a section noun (or two: `Formal Education`),
# with NO hedge word and NO binding word (`_LABEL_BINDS`). Such a line directly after a
# heading -- `Preferred Qualifications\nEducation\n- Master's degree in ...` (CVS) -- names
# what the list under the heading is about; it does not end the heading's reach. The
# passthrough is narrow by construction: only the FIRST non-blank line after the heading
# (or a chain of such labels) passes through, and any other header-like line -- above all a
# BINDING one, `Requirements:` (h18/h20) -- ends the reach exactly as today.
_BARE_SUBLABEL = re.compile(
    r"^\s*(?:formal\s+)?"
    r"(?:education|experience|skills?|certifications?|licenses?|licences?|training|background|knowledge)"
    r"\s*:?\s*$",
    re.IGNORECASE,
)


def _is_bare_sublabel(text: str, line_start: int) -> bool:
    """Whether the line at `line_start` is a bare section-noun label (T413 A): one or two
    section-noun words, no hedge word, no binding word (`_LABEL_BINDS`)."""
    end = text.find("\n", line_start)
    line = text[line_start: len(text) if end < 0 else end]
    if _BARE_SUBLABEL.match(line) is None:
        return False
    return _LABEL_BINDS.search(line) is None


def governing_headings(
    text: str,
    units: list[tuple[int, str]],
    line_headings: dict[int, tuple[bool, str | None]] | None = None,
) -> list[int | None]:
    """For each unit, the index of the heading unit that governs it, or None.

    A heading unit is itself ungoverned, and a later heading ENDS the earlier one's reach
    whether or not it says anything, so context never passes through a nested heading.

    The reach also ends where the list does, because `qualifications_span`'s own bound (the
    next header-like line or EOF) would carry `Nice to have:` over the paragraph after its
    bullets and drop a genuine `We require 8 years of experience.` there. So an UNMARKED line
    ends it after a bulleted one, or after a BLANK LINE once the heading has governed something
    (a list of plain lines). A bulleted line after a blank one continues it, since a loose list
    separates its items that way, and an OR link line never ends it, since it joins two items.
    A plain line that reads as a section of its own (`_SECTION_BREAK`) ends it too, without
    becoming a heading, so it can never govern what follows.
    """
    # Keyed on a line's start and read from the line alone, so `detect` shares one memo across
    # the scopes it splits the same text into.
    if line_headings is None:
        line_headings = {}
    governing: list[int | None] = []
    current: int | None = None
    current_key = prev_line = -1
    governed = listed = False
    prev_end = 0
    # T413 A: whether the next line may pass through a bare sub-label chain. Reset at every
    # heading; cleared by the first governed content line that is not such a label.
    sublabel_open = False
    for index, (offset, unit) in enumerate(units):
        heading, line, key = _on_heading_line(
            text, offset, unit, line_headings, sublabel_open
        )
        # A whitespace-only line is an empty line (T413 follow-up): Apple writes
        # "Preferred Qualifications  \n\n  \n\n  \n* Master's ..." and the ws units
        # alone ended the reach. Such a unit governs nothing and counts as nothing
        # governed; the blank-line bound still reads the raw text between units, so a
        # ws line after governed content ends the reach exactly as an empty line does.
        if not heading and not unit.strip():
            governing.append(current)
            # `prev_end` stays at the last real unit, so the blank-line bound below still
            # sees a blank line this ws line follows (breaker swarm: "...\n\n  \nWe require"
            # revived an ended hedge and turned a binding bar preferred).
            prev_line = line
            continue
        if heading:
            if key != current_key:
                current, current_key = index, key
                governed = listed = False
                # The first-line sub-label exemption opens ONLY for a whole-line heading
                # (the cached LINE-level test). An item/leading-label heading (`Nice to have:
                # Databricks ...`) already carries content on its own line, so its content has
                # begun and the exemption is closed (design 1.3).
                sublabel_open = bool(line_headings.get(line, (False, None))[0])
        elif current is not None and line != prev_line:
            marked = _LIST_MARK.match(text, line) is not None
            end = text.find("\n", line)
            # A bare sub-label as the FIRST line(s) after the heading does not end the
            # reach (T413 A) -- the passthrough may only ADD reach, in that position,
            # never remove it anywhere: past its bound a bare sub-label behaves exactly
            # as main's header test decides for that line (`Experience` is a heading
            # there and ends the reach; a lowercase `experience` is governed content and
            # must not) (breaker B2). `sublabel_open` is cleared by the first governed
            # content line, and h13's plain-list bound is kept.
            bare_passthrough = sublabel_open and (
                _is_bare_sublabel(text, line)
                or line_headings.get(line, (False, None))[1] == "sublabel"
            )
            if bare_passthrough:
                pass
            elif _is_bare_sublabel(text, line) and _looks_like_header(
                text[line : len(text) if end < 0 else end]
            ):
                # Past its bound a header-like bare sub-label ends the reach without
                # becoming a heading that governs what follows.
                current = None
            elif not marked and _OR_LEAD.match(unit) is None and (
                listed
                or (governed and _BLANK_LINE.search(text, prev_end, offset))
                or _SECTION_BREAK.fullmatch(text[line : len(text) if end < 0 else end].strip())
            ):
                current = None
            listed = listed or marked
        governing.append(None if heading else current)
        governed = governed or (current is not None and not heading)
        # C6 + C4: the close test reads the SAME memoised blend as the passthrough --
        # one classification per line start, never a re-classification per unit of a
        # flattened line (the cached kind IS the decorated-sublabel half of the blend).
        if current is not None and not heading and not (
            _is_bare_sublabel(text, line) or line_headings.get(line, (False, None))[1] == "sublabel"
        ):
            sublabel_open = False
        prev_end, prev_line = offset + len(unit), line
    return governing


_LIST_MARK = re.compile(r"[ \t]*[•‣●\-\*]")
# An unmarked line that opens a new section which `_looks_like_header` does not recognise: a
# label alone (`What you'll bring:`, `Who you are:`), or a requirement-section phrase written
# without its colon (`Required skills`, `Must haves`, `What we're looking for`). In a list of
# plain lines nothing else separates two sections, so a hedge heading's reach ran through it
# and demoted the next section's bars. It only ENDS a reach -- a hedge it holds (`Nice to have
# but not required:`) reaches nothing -- so a wrong match keeps a bar required, the fail-safe.
_SECTION_BREAK = re.compile(
    r"[A-Za-z][A-Za-z /&'’-]{0,58}:"
    r"|(?:required(?:\s+(?:skills?|qualifications?|experience|knowledge))?|must[\s-]haves?|"
    r"what\s+(?:you|we)(?:['’]ll|\s+will|['’]re|\s+are)?\s+(?:bring|need|looking\s+for)|"
    r"who\s+you\s+are)\s*:?",
    re.IGNORECASE,
)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")


_BULLET_LEAD = re.compile(r"[\s•‣●\-\*]*")
_OR_LEAD = re.compile(_BULLET_LEAD.pattern + r"or(?:\s+|$)", re.IGNORECASE)
# One arm of the inline twin: the bullet without its marker, its leading OR or its full stop,
# because the alternative escapes read `[^.\n]` across the `or` they join.
_ARM_LEAD = re.compile(_BULLET_LEAD.pattern + r"(?:or(?:\s+|$))?", re.IGNORECASE)
_ARM_TAIL = re.compile(r"[\s.;!?]*$")


def _or_only(unit: str) -> bool:
    return _OR_LEAD.fullmatch(unit) is not None


def _arm(unit: str) -> str:
    return _ARM_TAIL.sub("", _ARM_LEAD.sub("", unit, count=1), count=1)


# The bullet `_SENTENCE_SPLIT` consumes before an inline item, so the item's own text no longer
# shows it. Same marker class as the splitter's bullet branch.
_INLINE_BULLET_BEFORE = re.compile(r"[•‣●\-\*]\s+$")


def _opens_item(text: str, offset: int) -> bool:
    """Whether the unit at `offset` starts a list item: a line, or an inline bullet."""
    return (
        offset == 0
        or text[offset - 1] == "\n"
        or _INLINE_BULLET_BEFORE.search(text[max(0, offset - 8):offset]) is not None
    )


def alternative_groups(
    text: str, units: list[tuple[int, str]], governing: list[int | None]
) -> list[str | None]:
    """For each unit joined to its neighbours by an explicit OR between lines, the group
    written as its inline twin (`arm or arm or arm`), else None.

    The link is a list item that is only `OR`, or one that opens with it. An item opens a line,
    or follows an inline bullet the splitter cut on (`… • OR Associate's Degree …`, one line
    holding the whole list, which is how posting 261677 states its ladder). It joins the units
    either side, never a heading, and never across one. The group is then read by each
    pattern's OWN alternative escapes, exactly as the one-line sentence would be: `or` stays
    out of `_CLAUSE_BOUNDARY`, and a list form waives nothing its inline twin would not.
    """
    groups: list[list[int] | None] = [None] * len(units)
    for index, (offset, unit) in enumerate(units):
        if not _opens_item(text, offset) or not _OR_LEAD.match(unit):
            continue
        before, after = index - 1, index + 1 if _or_only(unit) else index
        if before < 0 or after >= len(units) or _or_only(units[before][1]):
            continue
        if _or_only(units[after][1]) or governing[before] != governing[after]:
            continue
        if any(_on_heading_line(text, *units[i])[0] for i in (before, after)):
            continue
        group = groups[before] or [before]
        group.append(after)
        groups[before] = groups[after] = group
    return [
        None if group is None else " or ".join(_arm(units[i][1]) for i in group)
        for group in groups
    ]


def _clause_bounds(unit: str, lo: int, hi: int) -> tuple[int, int]:
    """The bounds of the clause CONTAINING [lo, hi), for a cue or subject search.

    A span that CROSSES a boundary grows its clause to contain itself rather than being
    reported as an empty or inverted range. That case is real, not defensive: the
    sentence-scoped patterns exist precisely because their match spans a comma.
    """
    clo, chi = 0, len(unit)
    for match in _CLAUSE_BOUNDARY.finditer(unit):
        if match.end() <= lo:
            clo = match.end()
        elif match.start() >= hi:
            chi = match.start()
            break
    return clo, chi


def _in_idiom(
    low: str, span_lo: int, span_hi: int, idioms: tuple[re.Pattern[str], ...]
) -> bool:
    """Is this cue occurrence wholly inside a fixed idiom where it carries no polarity?

    An idiom is NOT a suppressor and not a hedge: it cancels nothing, it makes the cue
    INVISIBLE, so detection proceeds as if the words were absent. Applied to both cue
    searches, because the same boilerplate lands inside a span as often as outside one.
    """
    return any(
        m.start() <= span_lo and span_hi <= m.end()
        for rx in idioms
        for m in rx.finditer(low)
    )


def _cue_outside(
    unit: str,
    lo: int,
    hi: int,
    cues: tuple[str, ...],
    idioms: tuple[re.Pattern[str], ...],
) -> str | None:
    """A polarity cue outside the span but inside the span's own CLAUSE.

    Clause-bounded, not unit-bounded. Unit-bounded, "We do not require a degree, but 5 years
    of experience is required." dropped the genuine floor because of the `not` in the FIRST
    clause and returned `eligible` with zero rows.
    """
    clo, chi = _clause_bounds(unit, lo, hi)
    low = unit.casefold()
    for cue in cues:
        for match in re.finditer(rf"(?<!\w){re.escape(cue)}(?!\w)", low):
            if match.start() < clo or match.end() > chi:
                continue
            if _in_idiom(low, match.start(), match.end(), idioms):
                continue
            if match.end() <= lo or match.start() >= hi:
                return cue
    return None


def _cue_inside(
    unit: str,
    lo: int,
    hi: int,
    cues: tuple[str, ...],
    consumes: tuple[str, ...],
    idioms: tuple[re.Pattern[str], ...],
) -> str | None:
    """A cue INSIDE the span is invisible to _cue_outside, and that blind spot is a wrong
    verdict in both directions.

    "A current polygraph is not required for this position." matched from `polygraph` through
    `required`, hiding the `not` in the pattern's own wildcard gap. A pattern whose subject
    IS the restriction declares the cues it legitimately consumes in the catalog.
    """
    low = unit.casefold()
    keep = {c.casefold() for c in consumes}
    for cue in cues:
        if cue.casefold() in keep:
            continue
        for match in re.finditer(rf"(?<!\w){re.escape(cue)}(?!\w)", low):
            if _in_idiom(low, match.start(), match.end(), idioms):
                continue
            if match.start() >= lo and match.end() <= hi:
                return cue
    return None


def _suppressed(
    text: str,
    lo: int,
    hi: int,
    suppressors: tuple[re.Pattern[str], ...],
    bounds: tuple[int, int] | None = None,
    before_only: bool = False,
    introducer: bool = False,
    inside_span: bool = False,
    aside_owned: bool = False,
    muted: tuple[int, int] | None = None,
) -> str | None:
    """Run a suppressor list against whatever string it is handed, outside the span.

    Scope is the caller's choice and the scopes are NOT interchangeable: polarity and
    SUBJECT belong to a CLAUSE, a qualifying ESCAPE belongs to the POSTING.

    `bounds` restricts the search to a clause (`suppressed_by_unit`, `subject_suppressors`).
    `introducer` additionally admits a hedge separated from the clause by delimiters ONLY,
    so "Nice to have: 10 years of experience." is not read as a hard requirement, while
    "Ideally 10 years; 5 years is required." keeps the second floor. `before_only` requires
    the match to precede the span, because a grammatical subject precedes its predicate.
    `inside_span` is for `abstain_by` alone (finding 45): an abstention is not a
    cancellation, so admitting a match inside the span can only turn a decided row into
    `unknown`, never the reverse, and the in-field patterns swallow the escape into the span.
    `aside_owned` is for the hedge path alone: it drops a hedge that a parenthetical aside of
    its own has claimed (`_hedge_owned_by_an_aside`), or an adverb after the bar opening an adjunct
    (`_hedge_opens_an_adjunct`). `muted` is a range in which no match counts.
    """
    clo, chi = bounds if bounds is not None else (0, len(text))
    for rx in suppressors:
        for match in rx.finditer(text):
            if muted is not None and muted[0] <= match.start() < muted[1]:
                continue
            if aside_owned and (
                _hedge_owned_by_an_aside(text, lo, hi, match.start(), match.end(), suppressors)
                or _hedge_opens_an_adjunct(text, hi, match.start(), match.end())
            ):
                continue
            inside = clo <= match.start() and match.end() <= chi
            intro = (
                introducer
                and match.end() <= clo
                and any(
                    gap.match(text[match.end():clo]) is not None
                    for gap in (_ONLY_DELIMS, _NEGATED_ASIDE_GAP)
                )
            )
            if not (inside or intro):
                continue
            if before_only:
                # A frame marked `own_count` ends at the count it frames; it silences no other.
                if "own_count" in rx.groupindex and match.end() != lo:
                    continue
                if match.end() <= lo:
                    return match.group(0)
                continue
            if inside_span or match.end() <= lo or match.start() >= hi:
                return match.group(0)
    return None


# An item's OWN mandate: the heading's hedge does not reach a bar that states one (T216), so
# `Preferred:\n- Must have 5 years ...` and `Desired:\n- 20+ years' experience ... required` read
# as they would with no heading. Only the bar's own counts, in two closed forms:
#   - `_ITEM_MUST`: the item OPENS `must have|possess|bring|be`, in the bar's clause, bare or after
#     its own subject (`the|all` + `candidate(s)|applicant(s)`, or `you`): `Candidates must have
#     ...`, `Must be able to obtain ... clearance`;
#   - `_BAR_PREDICATE`: the bar's clause states `required|mandatory|essential|a must` (`... is
#     required`, `... required.`, `... is a must`), reached from the bar without crossing
#     `_PREDICATE_BREAK`: a relative or subordinate opener (`who whom whose that which where if
#     when unless`) or a phrase that starts a new object (`for` a person, `for candidates|
#     applicants|individuals|persons|people|those|anyone|employees|hires|staff`, or a `to`
#     infinitive, `to` before any word but `the a an this these those its their our your`), so
#     `... for candidates who must travel` and `... with a willingness to travel required` bind
#     nothing while `... for this role is required` does.
# `required|mandatory|essential` after a determiner or a relative pronoun is attributive, `the
# required tooling`, `the essential duties`, and binds nothing; after a conditional (`as if when
# ever where unless deemed only extent`, the clearance patterns' own guard words plus `extent`,
# and `should ... be`) it binds nothing either. `minimum` is deliberately absent: measured under
# hedge headings it states a preference's threshold (`Preferred Qualifications:\n- Minimum 5
# years ...`), not a mandate.
# A mandate past the bar's clause counts only as the item's last word (`_item_final_mandate`, T245).
_ITEM_MUST = re.compile(
    r"(?:(?:(?:the|all)\s+)?(?:candidates?|applicants?)\s+|you\s+)?must\s+(?:have|possess|bring|be)(?!\w)",
    re.IGNORECASE,
)
_BAR_PREDICATE = re.compile(
    r"(?<!\w)(?:a\s+must|(?<!\bthe\s)(?<!\ba\s)(?<!\ban\s)(?<!\ball\s)(?<!\bany\s)(?<!\bof\s)"
    r"(?<!\bthat\s)(?<!\bwhich\s)(?<!\bwho\s)(?<!\bwith\s)(?<!\bincluding\s)"
    r"(?<!\bas\s)(?<!\bif\s)(?<!\bwhen\s)(?<!ever\s)(?<!\bwhere\s)(?<!\bunless\s)"
    r"(?<!\bdeemed\s)(?<!\bonly\s)(?<!\bextent\s)"
    r"(?:required|mandatory|essential))(?!\w)",
    re.IGNORECASE,
)
_SHOULD_BE = re.compile(r"(?<!\w)should(?:\s+[\w'’-]+){1,3}?\s+be\s+$", re.IGNORECASE)
_PREDICATE_BREAK = re.compile(
    r"(?<!\w)(?:(?:who|whom|whose|that|which|where|if|when|unless)(?!\w)"
    r"|for\s+(?:candidates?|applicants?|individuals?|persons?|people|those|anyone|employees?|"
    r"hires?|staff)(?!\w)"
    r"|to\s+(?!(?:the|a|an|this|these|those|its|their|our|your)(?!\w))[a-z])",
    re.IGNORECASE,
)


def _item_mandates(
    text: str, lo: int, hi: int, start: int, hedges: tuple[re.Pattern[str], ...]
) -> bool:
    """Whether the item at `start` states the bar at [lo, hi)'s own mandate (`_ITEM_MUST`,
    `_BAR_PREDICATE`, or `_item_final_mandate` past the bar's clause)."""
    clo, chi = _clause_bounds(text, lo, hi)
    item = _BULLET_LEAD.match(text, start).end()  # type: ignore[union-attr]
    if clo <= item <= lo and _ITEM_MUST.match(text, item):
        return True
    for cue in _BAR_PREDICATE.finditer(text, max(clo, item, lo), chi):
        if _PREDICATE_BREAK.search(text, hi, cue.start()):
            return False
        if not _SHOULD_BE.search(text, 0, cue.start()):
            return True
    return _item_final_mandate(text, hi, chi, hedges)


# The item's mandate that ENDS it past the bar's clause, over a comma or an `and` (T245): `Minimum 5
# years of experience in Warehouse and Logistics required.` and `3 years Lean Continuous Improvement
# experience, required.` stated their own mandate where `_clause_bounds` could not see it, and read
# as the heading's preference. It is the bar's only when nothing between them could own it: no
# other bar (a duration or a credential) or second head noun (`..., and prior banking experience is
# required`), no hedge, no negation or contrast, no `;`/`:`, no sentence break the splitter missed
# (`teams.Excellent ... skills are required.`), no aside the cue sits inside with words of its own
# (`(C/C++, Python a must)`; a bare `(required)` is the bar's) and no `_PREDICATE_BREAK`. So
# `Bachelor's degree preferred, high school diploma or equivalent required.` binds nothing to the
# bachelor's.
_ITEM_FINAL_TAIL = re.compile(r"[\s.!?)\]]*")
_ITEM_FINAL_BLOCK = re.compile(
    rf"[;:]|(?<!\w)(?:not|no|but|while|whereas|except)(?!\w)"
    rf"|{_COUNT}\s*\+?\s*(?:years?|yrs?|months?|mos?)(?!\w)"
    r"|(?<!\w)(?:degrees?|diplomas?|GED|certificat\w*|licen[cs]\w*|clearances?|bachelor\w*|"
    r"masters?|master['’]s|associates?|associate['’]s|MBA|Ph\.?\s?D|doctorate)(?!\w)"
    r"|(?<!\w)(?:experiences?|background|knowledge|expertise|proficiency|familiarity|understanding|"
    r"skills?)(?!\w)"
    r"|(?-i:(?:\s|(?<=[a-z]{2}))\.(?=[A-Z][a-z]))",
    re.IGNORECASE,
)


_AFTER_COMMA = re.compile(
    r"\s*(?:(?:and|which|that|this|it)\s+)?(?:(?:is|are)\s+)?(?:(?:also|absolutely|strictly)\s+)?",
    re.IGNORECASE,
)


def _item_final_mandate(
    text: str, hi: int, chi: int, hedges: tuple[re.Pattern[str], ...]
) -> bool:
    """Whether the item's LAST word is a mandate past the clause ending at `chi` that binds the bar
    ending at `hi`."""
    cues = list(_BAR_PREDICATE.finditer(text, chi))
    if not cues or _ITEM_FINAL_TAIL.fullmatch(text, cues[-1].end()) is None:
        return False
    cue = cues[-1]
    between = text[hi : cue.start()]
    # Past a comma outside an aside the cue may govern a NEW noun phrase (`5 years of experience in
    # retail, reliable transportation required.`), so it binds only straight after the comma or
    # after a bare connector (`..., required.`, `..., which is required`, `..., and is required`).
    listed = _ASIDE.sub(lambda m: " " * len(m.group()), between)
    comma = listed.rfind(",")
    if comma >= 0:
        if _AFTER_COMMA.fullmatch(between, comma + 1) is None:
            return False
        between = between[:comma]
    aside = between.rfind("(")
    return not (
        _ITEM_FINAL_BLOCK.search(between)
        or _PREDICATE_BREAK.search(between)
        or _SHOULD_BE.search(text, 0, cue.start())
        or any(rx.search(between) for rx in hedges)
        or (aside > between.rfind(")") and between[aside + 1 :].strip())
    )


def _hedged_by_heading(
    heading: str,
    unit: str,
    lo: int,
    hi: int,
    hedges: tuple[re.Pattern[str], ...],
    introducer_only: bool = False,
) -> str | None:
    """The hedge introducer allowance, read over the inline twin `heading + " " + unit`.

    "Nice to have:\n- 5 years" then drops exactly when "Nice to have: - 5 years" would. The
    caller passes `_heading_text`, so `Preferred Qualifications:` reads as `Preferred:`, and a
    label opening the item (`- Experience: 5 years`) is read through (`_ITEM_LABEL`).
    `introducer_only` admits the heading's hedge and nothing inside the item's clause: the
    caller's list was never run over that clause, so a match there is not the heading's.
    A hedge after the heading's first coordinator is not the heading's (`_muted_heading`), and an
    item that states its own mandate takes no hedge from its heading (`_item_mandates`).
    """
    lead = _BULLET_LEAD.match(unit).end()  # type: ignore[union-attr]
    start = _item_start(unit)
    if start > lo:
        start = lead
    intro = f"{heading} {unit[:lead]}{unit[start:]}"
    shift = len(heading) + 1 - (start - lead)
    lo, hi = lo + shift, hi + shift
    clo, chi = _clause_bounds(intro, lo, hi)
    if _item_mandates(intro, lo, hi, len(heading) + 1, hedges):
        return None
    sup = _suppressed(
        intro, lo, hi, hedges,
        bounds=(clo, clo if introducer_only else chi), introducer=True, aside_owned=True,
        muted=_muted_heading(heading, hedges),
    )
    if sup is not None:
        return sup
    return None


# A count the catalog's years patterns read spelled out (T193): "five (5) years", "Five years". The
# digit is the posting's own number when it gives one; else the word maps through this closed list.
_SPELLED_COUNTS = {word: str(value) for value, word in enumerate(_COUNT_WORDS, start=1)}
_SPELLED_COUNT = re.compile(r"([a-z]+)(?:\s*\(\s*(\d{1,2})\s*\))?", re.IGNORECASE)


def _captures(match: re.Match[str]) -> dict[str, str]:
    """A match's non-empty captures, a spelled count read as its digits."""
    values: dict[str, str] = {}
    for name, value in match.groupdict().items():
        if not value:
            continue
        spelled = _SPELLED_COUNT.fullmatch(value)
        if spelled is not None and spelled.group(1).lower() in _SPELLED_COUNTS:
            value = spelled.group(2) or _SPELLED_COUNTS[spelled.group(1).lower()]
        values[name] = value
    return values


def _reading(values: dict[str, str]) -> frozenset[tuple[str, str]]:
    """A detection's captures, each `_alt` group under the name it stands in for.

    One regex cannot name a group twice, so a pattern's second layout captures the same value
    as `years_alt` (the resolver reads either). A bullet's own view and its heading view can
    read one bar through the two layouts, and this is what says it is the same bar.
    """
    return frozenset((name.removesuffix("_alt"), value) for name, value in values.items())


def _shifted(offset: int) -> Callable[[int], int]:
    return lambda p: offset + p


def _heading_reading(
    text: str,
    units: list[tuple[int, str]],
    heading_index: int,
    line_kinds: dict[int, str | None] | None = None,
) -> str | None:
    """The ONE reading of a heading unit both hedge consumers use (T413 follow-up).

    The physical line holding the heading unit is classified once: a "terminator" (binding
    or mixed) grants no hedge and no view, for ANY pattern; anything else (None, or a
    sub-label) falls back to `_heading_text` on the unit exactly as today.

    A "preference" reading is `seg[: m.end()] + ":"` where `seg` is the text from the
    heading unit's own offset to the end of its line and `m` is the FIRST `_PREF_WORD`
    match in `seg` (C5): cut at the end of the first preference word, a prefix of the
    stored body from `head_offset`, which `_views`' offset mapping needs -- the envelope
    (`📌`, `**…**`, trailing whitespace, CRLF) needs no separate reduction path.

    T413 follow-up (b): ONLY here, and only for a "preference" line, each whole-word
    `recommended` in that cut is replaced by `Preferred` (case-insensitive match,
    title-case replacement as the design spells it). The reading is internal -- it is
    what the family hedge vocabulary and `_muted_heading` read -- so a Recommended
    heading is exactly a Preferred heading at the same place for every pattern.
    `_heading_text` itself stays prefix-only and Recommended-blind.
    """
    head_offset, head_unit = units[heading_index]
    end = text.find("\n", head_offset)
    line_end = len(text) if end < 0 else end
    line_start = text.rfind("\n", 0, head_offset) + 1
    # C4: the physical line is classified (and sliced) ONCE per line start per scope (the
    # memo the caller hands in), never per distinct inline heading on a flattened line.
    if line_kinds is not None and line_start in line_kinds:
        kind = line_kinds[line_start]
    else:
        kind = _classify_heading_line(text[line_start:line_end])
        if line_kinds is not None:
            line_kinds[line_start] = kind
    if kind == "terminator":
        return None
    if kind == "preference":
        m = _PREF_WORD.search(text, head_offset, line_end) or _IDEALLY.search(
            text, head_offset, line_end
        )
        if m is not None:
            return _RECOMMENDED_WORD.sub("Preferred", text[head_offset : m.end()] + ":")
        if _BEYOND_HEADING.search(text, head_offset, line_end) is not None:
            return "Preferred:"
        return _RECOMMENDED_WORD.sub("Preferred", _heading_text(text[head_offset:line_end]))
    return _heading_text(head_unit)


def _view_text(head: str, unit: str) -> str:
    """A governed unit read as its inline twin: heading reading, then the bullet's body."""
    return f"{head} {unit[_item_start(unit):]}"


def _views(
    units: list[tuple[int, str]],
    governing: list[int | None],
    pattern: PatternSpec,
    readings: dict[int, str | None],
    bar_hedges: tuple[re.Pattern[str], ...] = (),
    indices: Iterable[int] | None = None,
) -> Iterator[tuple[int, str, Callable[[int], int], int | None, tuple[int, int] | None]]:
    """(unit index, text, offset map, join, muted range) for every unit, or for `indices` only.

    A PREFERRED pattern also reads each governed unit as its inline twin, heading then bullet,
    so "Nice to have:\n- 5 years of experience." carries the same `preferred` row as its
    one-line form. `join` is where the bullet starts in that text, and only a match that
    crosses it is new. A required pattern never gets this view: a heading may weaken a bar,
    and "Must Have:\n- A bachelor's degree." must never read as the bar its one-line form is.

    The heading text comes from `readings` (computed once per heading index beside
    `governing`, never per unit), so a terminator heading supplies no view at all. A muted
    heading (`_muted_heading` over the reading) yields its muted RANGE beside the view:
    `detect` skips a heading-view match whose `lo` falls inside it, so a muted heading
    cannot supply a preferred-pattern view (R2:110-121) -- and the pattern regex still
    runs exactly once, over the view, in `detect`.
    """
    for index in range(len(units)) if indices is None else indices:
        offset, unit = units[index]
        yield index, unit, _shifted(offset), None, None
        heading = governing[index]
        if heading is None or pattern.requiredness != "preferred":
            continue
        head = readings.get(heading)
        if head is None:
            continue
        # The pattern's own hedge words, else the catalog's bar-hedge words (handed in
        # from `detect`, which reads them off a sibling pattern that declares them).
        hedges = pattern.suppressed_by_unit or pattern.hedged_by_tail or bar_hedges
        muted = _muted_heading(head, hedges)
        lead = _item_start(unit)
        join = len(head) + 1
        head_offset = units[heading][0]

        def at(p: int, h: int = head_offset, o: int = offset + lead, j: int = join) -> int:
            return h + p if p < j else o + p - j

        yield index, _view_text(head, unit), at, join, muted


@dataclass(frozen=True)
class _Hay:
    """Lower-cased texts (one scope's units, or its heading views) joined for substring search.

    `ids[k]` is the unit index text `k` belongs to. A text that holds a character
    `re.IGNORECASE` folds onto ASCII is None and is never filtered out.
    """

    texts: list[str | None]
    ids: list[int]
    joined: str | None  # None when any text is unfilterable: fall back to testing each one
    starts: list[int]

    @staticmethod
    def of(texts: list[str], ids: list[int]) -> _Hay:
        lows = [None if ODD_CASE.search(t) else t.lower() for t in texts]
        if None in lows:
            return _Hay(lows, ids, None, [])
        starts = [0]
        for low in lows[:-1]:
            starts.append(starts[-1] + len(low or "") + 1)
        return _Hay(lows, ids, "\0".join(low or "" for low in lows), starts)

    def may_match(self, sets: tuple[tuple[str, ...], ...]) -> set[int]:
        """Unit indices whose text can match a pattern with these necessary literals.

        With a joined text, only the first set is searched for (occurrences, not texts), then
        each hit is checked against every set. A literal found across a join can only keep a
        text, never drop one.
        """
        if self.joined is None:
            return {
                self.ids[k]
                for k, low in enumerate(self.texts)
                if low is None or may_match(low, sets)
            }
        hits: set[int] = set()
        for literal in sets[0]:
            at = self.joined.find(literal)
            while at >= 0:
                hits.add(bisect_right(self.starts, at) - 1)
                at = self.joined.find(literal, at + 1)
        return {
            self.ids[k]
            for k in hits
            if (low := self.texts[k]) is not None and may_match(low, sets)
        }


def detect(
    body_text: str, catalog: RulesCatalog, *, enabled_families: frozenset[str]
) -> list[Detection]:
    """Every catalogued detection in one posting version's body text.

    Ordered by (family order in the catalog, span start). Requirement ordinal is dense from
    0 in exactly this order, and store/eligibility.py assigns ordinals by enumerate, so the
    caller passes a pre-sorted list rather than setting ordinals itself.
    """
    found: list[Detection] = []
    # Tail-hedged bars carried as their family's `preferred` twin, and bounded bars carried as its
    # ceiling, merged after the loop so a row that already reached the same span is not written
    # twice. A bar carried on its HEADING's hedge alone is also absorbed by any row of its family
    # over the same bar, as a carrier is, because a sibling that read the bar decided it (T235).
    carried: list[Detection] = []
    heading_carried: list[Detection] = []
    # `split_units` is pure in (text, scope) and this loop only READS `offset` and `unit`,
    # never mutating the list or the tuples, so one split per scope is shared across every
    # pattern instead of being recomputed once per pattern (~55 times per posting).
    # Keyed on the scope string a pattern actually declares, so a scope no enabled pattern
    # uses is never computed and nothing here depends on how many scopes the catalog allows.
    units_by_scope: dict[str, list[tuple[int, str]]] = {}
    # Heading context, computed once per scope beside the units and never folded into them.
    # The heading readings are part of it: one per governing heading index, built from
    # `set(governing)`, so neither `_views` nor the hedge call below re-classifies a
    # heading's physical line per governed unit (quadratic on a flattened line).
    context_by_scope: dict[
        str, tuple[list[int | None], list[str | None], dict[int, str | None]]
    ] = {}
    # Per scope, the lower-cased units and heading views a pattern's necessary literals are
    # searched in, so a unit no match can start in never reaches `finditer`.
    unit_hays: dict[str, _Hay] = {}
    view_hays: dict[str, _Hay] = {}
    # One classification per physical line across every scope, never per scope.
    line_headings: dict[int, tuple[bool, str | None]] = {}
    line_kinds: dict[int, str | None] = {}
    for family in catalog.families:
        if family.id not in enabled_families:
            continue
        twins = {pattern.id: pattern for pattern in family.patterns}
        for pattern in family.patterns:
            # A one-line hedge on a bar hedged_as a carrier carries it rather than dropping it.
            carries = pattern.hedged_as is not None and twins[pattern.hedged_as].carrier
            if (units := units_by_scope.get(pattern.scope)) is None:
                units = units_by_scope[pattern.scope] = split_units(body_text, pattern.scope)
            if pattern.scope not in unit_hays:
                unit_hays[pattern.scope] = _Hay.of(
                    [unit for _, unit in units], list(range(len(units)))
                )
            if pattern.scope not in context_by_scope:
                governing = governing_headings(body_text, units, line_headings)
                # C4: one line-classification memo (`line_kinds`), shared by every heading
                # built below and by both scopes -- a flattened line with thousands of inline
                # headings classifies its single physical line once, not once per heading.
                readings = {
                    heading: _heading_reading(body_text, units, heading, line_kinds)
                    for heading in set(governing)
                    if heading is not None
                }
                context_by_scope[pattern.scope] = (
                    governing,
                    alternative_groups(body_text, units, governing),
                    readings,
                )
            governing, alternatives, readings = context_by_scope[pattern.scope]
            # What each unit's OWN view appended, with its absolute span, so its heading view
            # adds only a new reading.
            # The catalog's bar-hedge words, read off any sibling that declares them, for
            # `_views`' muted-range test on a pattern that declares neither list.
            bar_hedges = next(
                (
                    sibling.hedged_by_tail
                    for sibling in family.patterns
                    if sibling.hedged_by_tail
                ),
                (),
            )
            own: dict[tuple[int, frozenset[tuple[str, str]]], list[tuple[int, int]]] = {}
            if never_matches(pattern.regex):
                continue
            indices: list[int] | None = None
            if literals := required_literals(pattern.regex):
                found_in = unit_hays[pattern.scope].may_match(literals)
                if pattern.requiredness == "preferred":
                    # A heading view is its own text: a match may cross the join.
                    if pattern.scope not in view_hays:
                        heads = [
                            (i, head) for i, g in enumerate(governing)
                            if g is not None and (head := readings.get(g)) is not None
                        ]
                        view_hays[pattern.scope] = _Hay.of(
                            [_view_text(head, units[i][1]) for i, head in heads],
                            [i for i, _head in heads],
                        )
                    found_in |= view_hays[pattern.scope].may_match(literals)
                if not found_in:
                    continue
                indices = sorted(found_in)
            for index, unit, at, join, muted in _views(
                units, governing, pattern, readings, bar_hedges, indices
            ):
                for match in pattern.regex.finditer(unit):
                    lo, hi = match.start(), match.end()
                    if join is not None and (
                        not lo < join < hi
                        or (muted is not None and muted[0] <= lo < muted[1])
                        or _item_mandates(
                            unit, lo, hi, join,
                            pattern.suppressed_by_unit or pattern.hedged_by_tail,
                        )
                    ):
                        continue
                    if _cue_outside(unit, lo, hi, catalog.negation_cues, pattern.cue_idioms):
                        continue
                    if _cue_inside(
                        unit, lo, hi, catalog.negation_cues, pattern.consumes_cues,
                        pattern.cue_idioms,
                    ):
                        continue
                    if _suppressed(body_text, at(lo), at(hi), pattern.suppressed_by):
                        continue
                    if _suppressed(unit, lo, hi, pattern.suppressed_by_sentence):
                        continue
                    if any(rx.match(unit, hi) for rx in pattern.suppressed_by_predicate):
                        continue
                    bounds = _clause_bounds(unit, lo, hi)
                    if _suppressed(
                        unit, lo, hi, pattern.subject_suppressors,
                        bounds=bounds, before_only=True,
                    ):
                        continue
                    abstained = _suppressed(
                        body_text, at(lo), at(hi), pattern.abstain_by, inside_span=True
                    )
                    if abstained is None:
                        # Searched over the UNIT, not over `body_text` with unit bounds: a
                        # bounded search on the whole body can be defeated by a longer match
                        # that starts inside the unit and ends past it, which `finditer`
                        # returns instead of the shorter one that fits. The unit string
                        # cannot produce that match at all.
                        abstained = _suppressed(
                            unit, lo, hi, pattern.abstain_by_sentence, inside_span=True
                        )
                    if abstained is None and pattern.abstain_by_adjacent:
                        # Own unit first, then the one immediately after it and no further.
                        # The forward step is the whole point: an equivalence escape is
                        # normally written as the NEXT sentence, while document scope let an
                        # alternative waive a bar arbitrarily far away (finding 4).
                        abstained = _suppressed(
                            unit, lo, hi, pattern.abstain_by_adjacent, inside_span=True
                        )
                        if abstained is None and index + 1 < len(units):
                            following = units[index + 1][1]
                            # The escape reaches back only if the following unit states no
                            # requirement of its OWN in this family. Distance alone cannot
                            # decide it (D-531): "A PhD is required. Equivalent experience
                            # may be substituted." and "A PhD is required. A bachelor's
                            # degree or equivalent experience is preferred." put the same
                            # escape regex at the same distance and must resolve OPPOSITELY.
                            # What separates them is ownership -- the second sentence states
                            # its own bar, so its `or equivalent` belongs to THAT bar and
                            # cannot waive the one before it.
                            owned = any(
                                other.regex.search(following) for other in family.patterns
                            )
                            if not owned:
                                abstained = _suppressed(
                                    following, 0, len(following),
                                    pattern.abstain_by_adjacent, inside_span=True,
                                )
                    if abstained is None and (group := alternatives[index]) is not None:
                        # An OR between lines, read as the one-line sentence it stands for,
                        # by the pattern's own same-sentence and adjacent escapes only.
                        abstained = _suppressed(
                            group, 0, len(group),
                            pattern.abstain_by_sentence + pattern.abstain_by_adjacent,
                            inside_span=True,
                        )
                    # A bar that reads its tail hedge after its abstains reads its clause and
                    # heading hedges after them too, so "Bachelor degree or 5 years of experience
                    # preferred." keeps the `unknown` row its split form keeps (T175).
                    waived = abstained is not None and bool(pattern.hedged_by_tail)
                    heading = governing[index]
                    inline = not waived and _suppressed(
                        unit, lo, hi, pattern.suppressed_by_unit,
                        bounds=bounds, introducer=True, aside_owned=True,
                    )
                    # ONE reading for the hedge machinery (T413 follow-up): a terminator
                    # heading hedges nothing and supplies no view, for any pattern. Read
                    # from the per-scope map, never re-classified per match.
                    heading_reading = (
                        readings.get(heading)
                        if join is None and heading is not None
                        else None
                    )
                    headed = (
                        not waived and not inline and join is None and heading is not None
                        and heading_reading is not None
                        and _hedged_by_heading(
                            heading_reading, unit, lo, hi,
                            pattern.suppressed_by_unit or pattern.hedged_by_tail,
                            introducer_only=not pattern.suppressed_by_unit,
                        )
                    )
                    hedged = bool(inline or headed)
                    # A bar only its HEADING hedges is carried as its `hedged_as` twin whenever the
                    # heading states a preference, not only when the twin is a carrier: the twin's
                    # own wording may not read the heading form ("Preferred Qualifications:\n-
                    # Ability to obtain a Secret clearance" wrote no row at all), and a row the twin
                    # did write over the same bar absorbs the carried one below (T235).
                    carried_by_heading = (
                        bool(headed) and pattern.hedged_as is not None
                        and any(rx.search(str(headed)) for rx in pattern.hedged_by_tail)
                    )
                    if hedged and not (carries or carried_by_heading):
                        continue
                    # After the abstains: an escape that waived the bar keeps its `unknown` row
                    # whatever the tail says, so an abstain is never folded into a carried or
                    # dropped row.
                    if hedged:
                        tail: tuple[int, bool] | None = (at(hi), True)
                    elif abstained is None and pattern.hedged_by_tail:
                        tail = _hedged_tail_end(
                            body_text, units_by_scope, pattern, unit, lo, hi, at, join,
                            units, index
                        )
                    else:
                        tail = None
                    if tail is not None:
                        # A bare negated bar drops it: it is not required, and nothing says it
                        # is preferred.
                        end, preference = tail
                        if preference and pattern.hedged_as is not None:
                            (heading_carried if headed and not carries else carried).append(
                                Detection(
                                    family=family.id,
                                    pattern=twins[pattern.hedged_as],
                                    span=(at(lo), end),
                                    values=_captures(match),
                                )
                            )
                        continue
                    # A ceiling is not a floor, whether or not an escape waived it: the bar is
                    # carried as its family's ceiling with `abstained` intact, so a waived bar
                    # keeps its `unknown` row and only its reading changes.
                    if pattern.bounded_above_as is not None and (
                        bounded := _bounded_above(unit, lo, hi, pattern.bounded_above_by)
                    ) is not None:
                        carried.append(
                            Detection(
                                family=family.id,
                                pattern=twins[pattern.bounded_above_as],
                                span=(at(bounded[0]), at(bounded[1])),
                                values=_captures(match),
                                abstained=abstained,
                            )
                        )
                        continue
                    values = _captures(match)
                    # Checked after every drop, so a suppressed own-view match hides nothing.
                    # "Preferred Qualifications:\n- 5 years of experience preferred." otherwise
                    # wrote its one preferred bar twice, once per view (T163).
                    # The same bar means the same captures AND the same text: the heading
                    # view's bullet-side part must overlap the own-view row. Equal captures
                    # alone would stand down a different bar in the same bullet, e.g. "3-5
                    # years ...; 3-7 years ... preferred." (both capture a lower bound of 3).
                    reading = (index, _reading(values))
                    if join is None:
                        own.setdefault(reading, []).append((at(lo), at(hi)))
                    elif any(
                        start < at(hi) and at(join) < end for start, end in own.get(reading, ())
                    ):
                        continue
                    found.append(
                        Detection(
                            family=family.id,
                            pattern=pattern,
                            # A heading-view row quotes its bar from the bullet on: the heading
                            # and every line between them are not the requirement.
                            span=(at(lo if join is None else join), at(hi)),
                            values=values,
                            abstained=abstained,
                        )
                    )
    # A row over exactly the span a sibling it `yields_to` wrote, abstained or not alike, is that
    # sibling's bar read a second way (T234): "5 years of sales or marketing experience" is both a
    # scoped bar and a domain list, and one bar is one row.
    found = [
        detection
        for detection in found
        if not detection.pattern.yields_to
        or not any(
            other.family == detection.family
            and other.pattern.id in detection.pattern.yields_to
            and other.span == detection.span
            and (other.abstained is None) == (detection.abstained is None)
            for other in found
        )
    ]
    for detection in carried + heading_carried:
        # A carrier has no reading of its own, so a row ANY pattern of its family wrote over the
        # same span is the same bar read another way, and the carrier would only duplicate it.
        by_family = detection.pattern.carrier or any(d is detection for d in heading_carried)
        if not any(
            (
                other.pattern is detection.pattern
                or (by_family and other.family == detection.family)
            )
            and other.span[0] < detection.span[1]
            and detection.span[0] < other.span[1]
            for other in found
        ):
            found.append(detection)
    order_of = {family.id: index for index, family in enumerate(catalog.families)}
    found.sort(key=lambda d: (order_of[d.family], d.span[0]))
    return found
