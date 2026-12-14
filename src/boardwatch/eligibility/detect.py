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
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache

from boardwatch.eligibility.catalog import PatternSpec, RulesCatalog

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
    r"(?<![\w.,$])(?<!option\s)(?<!level\s)(?<!grade\s)(?<!tier\s)(?<!step\s)(?<!phase\s)"
    r"(?<!stage\s)(?P<low>\d{1,2}(?:\.\d{1,2})?)\s*\+?(?:\s*(?P<months>months?))?[ \t]*\Z",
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

# Emoji/symbol and markdown prefix before a heading's words (T413 B): `📌 Preferred
# Qualifications`, `**Preferred Qualifications:**`, `## Requirements`. Explicit ranges --
# Python `re` has no \p. The prefix is shared by `_QUAL_HEADER`, `_HEDGE_HEADING` and
# `_looks_like_header` so a prefixed heading reads as the same heading everywhere.
# A bullet marker (`-`, `*`, `•`, …) is NEVER a heading prefix: `- Python` is a skill
# bullet, not a heading word with a bullet glued on, and stripping the marker let it end
# the hedge that governs the bullets after it (fix-1). Only emoji/symbol/markdown before
# heading WORDS may be stripped -- whitespace and `>` (a blockquote), `#`/`**`/`__`
# (markdown), or an emoji/symbol run with its joiners -- and the line must still pass the
# header tests on what remains.
_HEADING_PREFIX = (
    r"(?:[\s>]|#+\s*|\*\*\s*|__\s*"
    r"|[\u2190-\u24ff\u2600-\u27bf\u2b00-\u2bff\U0001f000-\U0001faff\ufe0f\u200d][\s\u200d\ufe0f]*)*"
)
_HEADING_PREFIX_RE = re.compile(rf"^{_HEADING_PREFIX}")
# What an emoji/symbol strip may leave behind: heading vocabulary only. An emoji before
# content words (`✅ Python`) is a decorated bullet, and a bare `Python` read as a heading
# whenever one word stands alone (`_ANY_HEADER` + path 1) -- so the strip is admitted only
# when the remainder is made of section words and hedge/binding words (fix-1). Markdown
# prefixes carry no such gate: `**Python**` is not a heading because the rest still fails
# the header tests (the closing `**` / `.` keeps it out), never because of the print.
_HEADING_VOCABULARY = re.compile(
    r"(?:qualifications?|skills?|requirements?|experiences?|knowledge|abilities|attributes|"
    r"competenc(?:y|ies)|education|expertise|background|certifications?|certificates?|"
    r"licen[cs]es?|licensure|registrations?|credentials?|capabilities|aptitudes|training|"
    r"responsibilities|duties|tasks|benefits|compensation|perks|traits|interests|equivalency|"
    r"preferred|desired|desirable|bonus|nice-to-haves?|recommended|required|minimum|basic|"
    r"mandatory|essential|additional|technical|professional|key|core|other|general|specialized|"
    r"relevant|work|job|roles?|nice|to|has|have|must|what|you|ll|will|get|gets|the|bring|"
    r"looking|for|are|we|our|your|us|a|an|overview|summary|about|team|role|position|opening|"
    r"opportunity|company|join|why|who|with|and|will)",
    re.IGNORECASE,
)

# A line matching one of the qualifications-section header phrasings the spec names.
# `(?:Basic|Preferred|Minimum)\s+` is optional so "Requirements" and "Basic Qualifications"
# are both recognized by one pattern.
_QUAL_HEADER = re.compile(
    rf"^{_HEADING_PREFIX}(?:(?:Basic|Preferred|Minimum)\s+)?"
    r"(?:Requirements|Qualifications|What You'?ll Need|Nice to Have|"
    r"You(?:'ll Have| Have)|Must Have)\s*:?\s*[\*_]*\s*$",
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


def _is_heading_vocabulary(rest: str) -> bool:
    """Whether an emoji/symbol-stripped remainder is heading vocabulary (fix-1): every
    word a section word, a hedge/binding word, or closed-class glue -- `📌 Preferred
    Qualifications` passes, `✅ Python` does not."""
    words = rest.rstrip(":").split()
    return bool(words) and all(
        _HEADING_VOCABULARY.fullmatch(word) is not None for word in words
    )


def _looks_like_header(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _QUAL_HEADER.match(stripped):
        return True
    # An emoji/symbol strip (fix-1): what remains must be heading vocabulary -- an emoji
    # before content words (`✅ Python`) is a decorated skill bullet, never a heading, even
    # though a lone capitalised word passes the title-case test below. A line with nothing
    # stripped reads exactly as it did before the prefix existed, so a bare `Python` keeps
    # main's reading and only a decorated one is newly refused.
    rest = _HEADING_PREFIX_RE.sub("", stripped, count=1).strip()
    if rest != stripped and not _is_heading_vocabulary(rest):
        return False
    stripped = rest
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
    # A `Recommended` hedge heading (`Recommended Qualifications`, esri) reads as a heading
    # here too. NARROW: only this shape is admitted -- a generic `_HEDGE_HEADING` match would
    # admit sentence-case lines (`Preferred skills and experience`, h104's pin), which the
    # title-case test deliberately excludes.
    return _RECOMMENDED_HEADING.match(stripped) is not None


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
    text: str, offset: int, unit: str, line_headings: dict[int, bool] | None = None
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
    # is shared. Each inline bullet still gets its own label check below.
    if line_headings is not None and start in line_headings:
        heading = line_headings[start]
    else:
        end = text.find("\n", offset)
        line = text[start : len(text) if end < 0 else end]
        # T413 A: a bare sub-label is not a heading for reach purposes -- it names what the
        # list under the governing heading is about, and must not end that reach. The
        # first-line-only bound is enforced in `governing_headings`.
        heading = (
            _looks_like_header(line) and not _or_only(line) and not _is_bare_sublabel(text, start)
        )
        if line_headings is not None:
            line_headings[start] = heading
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
    r"(?:qualifications?|skills?|requirements?|experiences?|knowledge|abilities|attributes|"
    r"competencies|education|expertise|background|certifications?|capabilities|aptitudes|training)"
)
_HEDGE_HEADING = re.compile(
    rf"^{_HEADING_PREFIX}(?:preferred|desired|desirable|bonus|nice[\s-]to[\s-]have|recommended)"
    rf"(?=(?:\s+{_HEDGE_HEADING_NOUN}(?:(?:\s*[&/+]\s*|\s+and\s+){_HEDGE_HEADING_NOUN})*)?"
    r"\s*:?\s*[\*_]*\s*$)",
    re.IGNORECASE,
)
# A `Recommended` hedge heading (T413 D): `recommended` as a hedge word in the patterns'
# own lists would fire inside sentences (`5 years of experience with LabView recommended` rescued
# a floor on main) and is measured to change real verdicts that way; as a heading shape it
# can only hedge a list. The heading reduces (`_heading_text`) to `Recommended:`, which the
# families' existing hedge vocabulary reads -- a heading is the one place the word states a
# preference for the whole list. Sized first: ~50 export bodies carry `Recommended
# <section-noun>` heading lines (esri ×38, `Recommended General/Managerial Experience` ×12)
# plus `Education & Experience Recommended:` postpositive ×33, every one a genuine
# preference heading. Sentence-case (`recommended qualifications`) is deliberately NOT
# admitted, matching h104's pin for the other hedge headings.
_RECOMMENDED_HEADING = re.compile(
    rf"^{_HEADING_PREFIX}(?:[Rr]ecommended\s+{_HEDGE_HEADING_NOUN}|{_HEDGE_HEADING_NOUN}\s+(?:[Rr]ecommended|[Dd]esired))"
    r"\s*:?\s*[\*_]*\s*$",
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


# A heading unit on its own list line keeps its bullet (`* Preferred Qualifications:`):
# the bullet is the splitter's, not the heading's, and never part of the hedge reading.
_HEADING_BULLET = re.compile(r"[\s•‣●\-\*]+")


def _heading_text(head: str) -> str:
    """The heading as its hedge reads: `Preferred Qualifications:` -> `Preferred:`.

    A PREFIX of the heading, never a rewrite, so an offset into it is an offset into the body's
    own heading and a span `_views` builds across it stays a slice of the stored body. Every
    family's own hedge vocabulary then decides, exactly as it does for `Preferred: 5 years`.

    The one exception is a leading bullet (`* Preferred Qualifications:`): the returned
    form slices from the heading's own words (`Preferred:`), still a stored-body slice,
    only without the bullet the splitter left on the unit (UST 1112117, the fix-1 fallout).
    The reduction fires only when what follows the bullet is itself a hedge heading, so a
    bullet before heading words hedges and a bullet before content words never does.
    """
    match = _HEDGE_HEADING.match(head)
    if match is not None:
        return f"{head[: match.end()]}:"
    lead = _HEADING_BULLET.match(head)
    if lead is not None:
        rest = _HEDGE_HEADING.match(head[lead.end() :])
        if rest is not None:
            return f"{head[lead.end() : lead.end() + rest.end()]}:"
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
    rf"^{_HEADING_PREFIX}(?:formal\s+)?"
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


def governing_headings(text: str, units: list[tuple[int, str]]) -> list[int | None]:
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
    line_headings: dict[int, bool] = {}
    governing: list[int | None] = []
    current: int | None = None
    current_key = prev_line = -1
    governed = listed = False
    prev_end = 0
    # T413 A: whether the next line may pass through a bare sub-label chain. Reset at every
    # heading; cleared by the first governed content line that is not such a label.
    sublabel_open = False
    for index, (offset, unit) in enumerate(units):
        heading, line, key = _on_heading_line(text, offset, unit, line_headings)
        # A whitespace-only line is an empty line (T413 follow-up): Apple writes
        # "Preferred Qualifications  \n\n  \n\n  \n* Master's ..." and the ws units
        # alone ended the reach. Such a unit governs nothing and counts as nothing
        # governed; the blank-line bound still reads the raw text between units, so a
        # ws line after governed content ends the reach exactly as an empty line does.
        if not heading and not unit.strip():
            governing.append(current)
            prev_end, prev_line = offset + len(unit), line
            continue
        if heading:
            if key != current_key:
                current, current_key = index, key
                governed = listed = False
                sublabel_open = True
        elif current is not None and line != prev_line:
            marked = _LIST_MARK.match(text, line) is not None
            end = text.find("\n", line)
            # A bare sub-label as the FIRST line(s) after the heading does not end the
            # reach (T413 A). `sublabel_open` is cleared by the first governed content
            # line, so a sub-label after content still ends the reach, and h13's
            # plain-list bound (blank line after governed lines) is kept. The check
            # applies on EVERY path -- not only inside the section-break condition --
            # because a sub-label that reaches here after governed content has already
            # spent its pass (fix-3): `Experience with cloud platforms\nExperience\n5
            # years ...` must keep its bar required, exactly as on main, where the bare
            # `Experience` line is a heading in its own right.
            bare_passthrough = sublabel_open and _is_bare_sublabel(text, line)
            if bare_passthrough:
                pass
            elif _is_bare_sublabel(text, line):
                # Past its bound a bare sub-label ends the reach, like any other
                # header-like line -- it does not become a heading that governs what
                # follows, so only a hedge heading's own reach is spent here.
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
        if current is not None and not heading and not _is_bare_sublabel(text, line):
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
    # T413 D (fix-2): `Recommended` hedges through exactly the same checks as `Preferred`
    # -- the binding-label and coordinator (T215 `_muted_heading`) rules above have already
    # run, so a bare `Recommended:` heading hedges here while `Required / Recommended:`
    # (muted past its coordinator) and `- Required: ...` (mandate) do not. The word stays
    # out of every pattern's own hedge list, so it never hedges inside a sentence. A pattern
    # declaring no hedge vocabulary is never heading-hedged under `Preferred` either (its
    # own list is empty above), so the supplement fires only where a list exists -- else it
    # would drop the preferred twin's own row under a Recommended heading (HP 1146223).
    if not hedges:
        return None
    sup_rec = _suppressed(
        intro, lo, hi, (_RECOMMENDED_SUPPLEMENT,),
        bounds=(clo, clo if introducer_only else chi), introducer=True, aside_owned=True,
        muted=_muted_heading(heading, (_RECOMMENDED_SUPPLEMENT,)),
    )
    return sup_rec


# The heading-only `Recommended` hedge (T413 D): admitted in `_hedged_by_heading` through
# the same `_suppressed` + `_muted_heading` + `_item_mandates` checks as every other hedge
# word, never in a pattern's own list -- so it hedges a list under a `Recommended` heading
# and never inside a sentence. `_heading_text` reduces the heading to its prefix
# (`Recommended Qualifications` -> `Recommended:`), exactly as it does for `Preferred:`.
_RECOMMENDED_SUPPLEMENT = re.compile(r"recommended", re.IGNORECASE)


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


def _views(
    units: list[tuple[int, str]], governing: list[int | None], pattern: PatternSpec
) -> Iterator[tuple[int, str, Callable[[int], int], int | None]]:
    """(unit index, text to match, text position -> absolute offset, join) for every unit.

    A PREFERRED pattern also reads each governed unit as its inline twin, heading then bullet,
    so "Nice to have:\n- 5 years of experience." carries the same `preferred` row as its
    one-line form. `join` is where the bullet starts in that text, and only a match that
    crosses it is new. A required pattern never gets this view: a heading may weaken a bar,
    and "Must Have:\n- A bachelor's degree." must never read as the bar its one-line form is.
    """
    for index, (offset, unit) in enumerate(units):
        yield index, unit, _shifted(offset), None
        heading = governing[index]
        if heading is None or pattern.requiredness != "preferred":
            continue
        head_offset, head = units[heading][0], _heading_text(units[heading][1])
        lead = _item_start(unit)
        join = len(head) + 1

        def at(p: int, h: int = head_offset, o: int = offset + lead, j: int = join) -> int:
            return h + p if p < j else o + p - j

        yield index, f"{head} {unit[lead:]}", at, join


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
    context_by_scope: dict[str, tuple[list[int | None], list[str | None]]] = {}
    for family in catalog.families:
        if family.id not in enabled_families:
            continue
        twins = {pattern.id: pattern for pattern in family.patterns}
        for pattern in family.patterns:
            # A one-line hedge on a bar hedged_as a carrier carries it rather than dropping it.
            carries = pattern.hedged_as is not None and twins[pattern.hedged_as].carrier
            if (units := units_by_scope.get(pattern.scope)) is None:
                units = units_by_scope[pattern.scope] = split_units(body_text, pattern.scope)
            if pattern.scope not in context_by_scope:
                governing = governing_headings(body_text, units)
                context_by_scope[pattern.scope] = (
                    governing, alternative_groups(body_text, units, governing)
                )
            governing, alternatives = context_by_scope[pattern.scope]
            # What each unit's OWN view appended, with its absolute span, so its heading view
            # adds only a new reading.
            own: dict[tuple[int, frozenset[tuple[str, str]]], list[tuple[int, int]]] = {}
            for index, unit, at, join in _views(units, governing, pattern):
                for match in pattern.regex.finditer(unit):
                    lo, hi = match.start(), match.end()
                    if join is not None and (
                        not lo < join < hi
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
                    headed = (
                        not waived and not inline and join is None and heading is not None
                        and _hedged_by_heading(
                            _heading_text(units[heading][1]), unit, lo, hi,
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
                    # `Recommended` carries exactly as `Preferred` does (fix-5):
                    # `_hedged_by_heading` has already run the mandate/muted/suppressed
                    # checks, so the carry test reads the heading's hedge word through
                    # the Preferred-equivalent -- a non-carrier twin carries a
                    # Recommended bar as it carries a Preferred one, and nothing
                    # bypasses those checks (blocker 2 stays shut: a binding label or
                    # a muted heading never reaches here with `headed` set).
                    headed_carried = (
                        _RECOMMENDED_SUPPLEMENT.sub("Preferred", str(headed)) if headed else ""
                    )
                    carried_by_heading = (
                        bool(headed) and pattern.hedged_as is not None
                        and any(rx.search(headed_carried) for rx in pattern.hedged_by_tail)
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
