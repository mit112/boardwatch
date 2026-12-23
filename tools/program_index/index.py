"""Check a program log's index against the headings themselves.

`DECISIONS.md` and `METRICS.md` each open with an index whose rows name a heading in either that
file or its closed archive (D-108). A row holds no line number: `tools.decisions` finds the
heading when it is asked. A stored number moved on *any* edit above a heading, so one new entry
rewrote about 1,400 rows and any two open branches conflicted (D-789).

The check reports a heading with no index row, an index row naming a heading that does not exist,
and a heading that appears twice. It repairs none of them, because that means inventing text a
human owes.

**Fenced code blocks are not read.** These logs quote their own index rows and their own
`grep -n '^## '` output inside fences, so a fence-blind scan would read an illustrative row as if
it were real and invent phantom duplicate headings. **The index is the first unbroken run of
index rows**, so a row-shaped line further down is prose, not an index entry — anchoring to the
last row-shaped line anywhere let one stray line switch off the missing-row check for everything
above it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class IndexSpec:
    """One live log, its closed archive, and how to recognise a heading and an index row.

    `heading` needs a `key` group. `row` needs `key` and `file` groups, and `num` for the line
    number a row held before D-789: the row is still read, so that the check can refuse it.
    """

    live: str
    archive: str
    heading: re.Pattern[str]
    row: re.Pattern[str]


SPECS: tuple[IndexSpec, ...] = (
    IndexSpec(
        live="DECISIONS.md",
        archive="DECISIONS-ARCHIVE.md",
        heading=re.compile(r"^## (?P<key>D-\d{3}) — "),
        row=re.compile(
            r"^\| (?P<key>D-\d{3}) \| (?P<file>DECISIONS(?:-ARCHIVE)?\.md) \|(?P<num> \d+ \|)?"
        ),
    ),
    IndexSpec(
        live="METRICS.md",
        archive="METRICS-ARCHIVE.md",
        heading=re.compile(r"^## (?P<key>.+)$"),
        row=re.compile(
            r"^\| (?P<file>METRICS(?:-ARCHIVE)?\.md) \|(?P<num> \d+ \|)? (?P<key>.+) \|$"
        ),
    ),
)


_FENCE = re.compile(r"^\s{0,3}(?:```|~~~)")


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """(1-based line number, line) for every line outside a fenced code block."""
    outside: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(text.split("\n"), start=1):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            outside.append((number, line))
    return outside


def _headings(text: str, pattern: re.Pattern[str]) -> tuple[dict[str, int], list[str]]:
    """{heading key: 1-based line}. A repeated key is ambiguous, so it resolves to nothing.

    Dropping the key rather than keeping the first occurrence means a row pointing at it
    reports "no heading" instead of leading a reader to a copy nobody chose.
    """
    seen: dict[str, list[int]] = {}
    for number, line in _prose_lines(text):
        match = pattern.match(line)
        if match is not None:
            seen.setdefault(match.group("key"), []).append(number)
    found = {key: numbers[0] for key, numbers in seen.items() if len(numbers) == 1}
    problems = [
        f"duplicate heading {key!r} at lines {', '.join(str(n) for n in numbers)}"
        for key, numbers in seen.items()
        if len(numbers) > 1
    ]
    return found, problems


def _index_block(spec: IndexSpec, live_text: str) -> list[tuple[int, re.Match[str]]]:
    """The first unbroken run of index rows. Row-shaped lines after it are prose."""
    block: list[tuple[int, re.Match[str]]] = []
    for number, line in _prose_lines(live_text):
        match = spec.row.match(line)
        if match is None:
            continue
        if block and number != block[-1][0] + 1:
            break
        block.append((number, match))
    return block


def check_index(spec: IndexSpec, live_text: str, archive_text: str) -> tuple[str, ...]:
    """Every disagreement between the index and the headings. Empty means the index is true."""
    positions: dict[str, dict[str, int]] = {}
    errors: list[str] = []
    for name, text in ((spec.live, live_text), (spec.archive, archive_text)):
        found, problems = _headings(text, spec.heading)
        positions[name] = found
        errors.extend(f"{name}: {problem}" for problem in problems)

    indexed: set[tuple[str, str]] = set()
    block = _index_block(spec, live_text)
    index_ends_at = block[-1][0] if block else 0
    for _number, match in block:
        name, key = match.group("file"), match.group("key")
        indexed.add((name, key))
        if match.group("num"):
            errors.append(f"{spec.live}: index row {key!r} holds a line number (D-789)")
        if key not in positions[name]:
            errors.append(f"{spec.live}: index row {key!r} has no heading in {name}")

    # The index's own heading sits above the index; only content below it owes a row.
    for name in (spec.live, spec.archive):
        for key, number in positions[name].items():
            if name == spec.live and number <= index_ends_at:
                continue
            if (name, key) not in indexed:
                errors.append(
                    f"{spec.live}: {name} heading {key!r} at line {number} has no index row"
                )

    return tuple(errors)
