"""Necessary literals of a compiled pattern, derived from its own regex AST.

`detect` runs every pattern over every unit of a posting, and nearly all of those scans find
nothing. A pattern's regex can say, without being run, what any match MUST contain: a literal
word or phrase, or one of a few alternatives. A unit whose lower-cased text holds none of them
cannot match, so `finditer` is skipped for it. Nothing here is listed by hand: the sets are read
off the compiled pattern (`re._parser.parse`), so a catalog edit can never leave them stale.

Soundness rules, each one a place a wrong answer would silently drop a real detection:
- A construct this module does not understand yields NO constraint. It never guesses.
- A literal is lower-case ASCII. The text is lower-cased and compared with `in`.
- Under `re.IGNORECASE` four non-ASCII characters match an ASCII letter (`ODD_CASE`); text that
  holds one is never filtered, because lower-casing it does not produce that letter.
- Only literals a match must CONSUME count. A lookaround reads text outside the match and is
  treated as the empty string.
"""

from __future__ import annotations

import re
from functools import cache
from re import _constants as _c  # type: ignore[attr-defined]
from re import _parser as _p  # type: ignore[attr-defined]
from typing import Any

# U+0130, U+0131, U+017F, U+212A: the characters `re.IGNORECASE` folds onto ASCII i, i, s, k.
ODD_CASE = re.compile("[İıſK]")

# Most alternatives one literal set may hold, and most sets kept per pattern. A bigger set is
# a weaker filter and a slower test; the choice is performance only, never soundness.
_MAX_SET = 64
_MAX_SETS = 3

LiteralSet = tuple[str, ...]
_Tokens = Any  # a parsed `SubPattern`: a sequence of (opcode, argument) pairs


def _exact(tokens: _Tokens) -> set[str] | None:
    """Every string `tokens` can match, lower-cased, or None when that is not a small finite set."""
    outs = {""}
    for op, arg in tokens:
        if op is _c.LITERAL:
            if arg > 127:
                return None
            opts = {chr(arg).lower()}
        elif op is _c.IN:
            opts = set()
            for item_op, item in arg:
                if item_op is not _c.LITERAL or item > 127:
                    return None
                opts.add(chr(item).lower())
        elif op is _c.SUBPATTERN:
            if arg[1] or arg[2]:  # an inline flag group changes what its body means
                return None
            sub = _exact(arg[3])
            if sub is None:
                return None
            opts = sub
        elif op is _c.BRANCH:
            opts = set()
            for branch in arg[1]:
                sub = _exact(branch)
                if sub is None:
                    return None
                opts |= sub
        elif op is _c.MAX_REPEAT or op is _c.MIN_REPEAT:
            low, high, body = arg
            if high is _c.MAXREPEAT or high > 1:
                return None
            sub = _exact(body)
            if sub is None:
                return None
            opts = sub | ({""} if low == 0 else set())
        elif op is _c.AT or op is _c.ASSERT or op is _c.ASSERT_NOT:
            opts = {""}  # consumes nothing
        else:
            return None
        outs = {a + b for a in outs for b in opts}
        if len(outs) > _MAX_SET:
            return None
    return outs


def _candidates(tokens: _Tokens) -> list[frozenset[str]]:
    """Every literal set found in `tokens`: each is necessary on its own."""
    found: list[frozenset[str]] = []
    run = {""}  # the literal run being built from adjacent exact tokens
    run_tokens: list[Any] = []  # the tokens `run` was built from

    def flush() -> None:
        nonlocal run, run_tokens
        if run != {""} and "" not in run:
            found.append(frozenset(run))
        run = {""}
        run_tokens = []

    for op, arg in tokens:
        exact = _exact([(op, arg)])
        if exact is not None:
            joined = {a + b for a in run for b in exact}
            if len(joined) <= _MAX_SET:
                run = joined
                run_tokens.append((op, arg))
                continue
            flush()
            run = set(exact)
            run_tokens = [(op, arg)]
            continue
        # The parser factors a common prefix out of an alternation (`years?|yrs?` is `y` then a
        # branch), so each branch is read with the literal run before it put back in front.
        before = run_tokens
        flush()
        if op is _c.SUBPATTERN:
            inner = _candidates(arg[3])
            found.extend(inner)
        elif op is _c.BRANCH:
            # Every branch must offer a set; any one of them may be the one that matched.
            per_branch = [_best(_candidates([*before, *branch])) for branch in arg[1]]
            if all(s is not None for s in per_branch):
                found.append(frozenset().union(*(s for s in per_branch if s is not None)))
        elif op in (_c.MAX_REPEAT, _c.MIN_REPEAT) and arg[0] >= 1:
            found.extend(_candidates(arg[2]))
    flush()
    return found


def _score(literals: frozenset[str]) -> tuple[int, int]:
    # Longer shortest literal first (rarer), then fewer alternatives (cheaper to test).
    return (min(map(len, literals)), -len(literals))


def _best(sets: list[frozenset[str]]) -> frozenset[str] | None:
    usable = [s for s in sets if s and all(s)]
    return max(usable, key=_score) if usable else None


def _prune(literals: frozenset[str]) -> LiteralSet:
    """Drop a literal that contains another: the shorter one is present whenever it is."""
    return tuple(
        sorted(x for x in literals if not any(y != x and y in x for y in literals))
    )


def literals_of(pattern: str, flags: int = 0) -> tuple[LiteralSet, ...]:
    """Up to three sets; EVERY match contains at least one literal of EACH set.

    Empty when nothing can be said, which means "never filter". Sets are ordered best first.
    """
    sets = [s for s in _candidates(_p.parse(pattern, flags)) if s and all(s)]
    sets.sort(key=_score, reverse=True)
    # A set is redundant when another set implies it: every literal of the other contains one
    # of its literals ({"year", "yr"} already implies {"y"}).
    kept: list[frozenset[str]] = []
    for one in sets:
        if not any(all(any(x in y for x in one) for y in other) for other in kept):
            kept.append(one)
    return tuple(_prune(s) for s in kept[:_MAX_SETS])


@cache
def required_literals(regex: re.Pattern[str]) -> tuple[LiteralSet, ...]:
    """`literals_of` for a compiled pattern, derived once per pattern object."""
    try:
        return literals_of(regex.pattern, regex.flags)
    except (re.error, RecursionError, OverflowError):  # pragma: no cover - never guess
        return ()


@cache
def never_matches(regex: re.Pattern[str]) -> bool:
    """True for `(?!)`, one FAILURE opcode, which the catalog gives a carrier (no regex of its
    own): it fails at every position."""
    tokens = _p.parse(regex.pattern, regex.flags)
    return len(tokens) == 1 and tokens[0][0] is _c.FAILURE


def may_match(low: str, sets: tuple[LiteralSet, ...]) -> bool:
    """False only when `low` (a lower-cased text with no `ODD_CASE` character) cannot match."""
    return all(any(literal in low for literal in one) for one in sets)
