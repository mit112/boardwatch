"""Entry point: `python -m tools.decisions --find <words>` / `--show D-113`.

Finding one decision should not cost reading the index. `DECISIONS.md`'s index block alone is
~114 KB (~28.6k tokens) and `METRICS.md` is 590 KB, so the documented "read the index, then the
one range" protocol charges the whole index for every lookup. This reads the index, prints only
the matching rows, and can emit the entry itself.

The index rows are the same ones `make index-check` keeps true (D-109). They hold no line number
(D-789): each lookup finds the heading in the file as it is now, so the range is never stale.

Exit codes: 0 a match was printed, 1 nothing matched, 2 the log could not be read.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tools.program_index.index import SPECS, IndexSpec, _headings, _index_block

DOCS = Path(__file__).resolve().parents[2] / "docs" / "program"

# key, file, title
Row = tuple[str, str, str]

_TITLE_CAP = 160

# `--log decisions` is the common case; SPECS carries METRICS too, and supporting it is a
# dict lookup rather than a second tool.
LOGS: dict[str, IndexSpec] = {"decisions": SPECS[0], "metrics": SPECS[1]}


class LogError(Exception):
    """The log could not be read."""


def _read(docs: Path, name: str) -> str:
    # `encoding="utf-8"` for the same reason program_index pins it: the headings carry em-dashes,
    # and a locale decoder turns every one of them into mojibake rather than an error.
    try:
        return (docs / name).read_text(encoding="utf-8")
    except OSError as exc:
        raise LogError(f"cannot read {name}: {exc}") from exc


def _rows(spec: IndexSpec, live_text: str) -> list[Row]:
    """(key, file, title) for every row in the authoritative index block.

    Reuse `program_index._index_block` rather than matching every row-shaped line. These logs
    quote example index rows inside code fences and carry row-shaped lines below the index, and
    the block is the *first unbroken run of rows outside a fence* — exactly the rows
    `make index-check` keeps true (D-108/D-109). A bare per-line scan would surface a fenced
    example as a real entry, so `--find` would report a phantom and `--show` would look for a
    heading that never existed. There are none in the logs today, which is precisely why this
    must not rely on it.
    """
    found: list[Row] = []
    for _number, match in _index_block(spec, live_text):
        title = match.string[match.end() :].strip().strip("|").strip()
        found.append((match["key"], match["file"], title))
    return found


def _find(rows: list[Row], words: list[str]) -> list[Row]:
    """Rows whose key or title contains every word, case-insensitively."""
    needles = [w.lower() for w in words]
    return [r for r in rows if all(n in f"{r[0]} {r[2]}".lower() for n in needles)]


def _line_of(headings: dict[str, dict[str, int]], file: str, key: str) -> int:
    """The line of the one heading for `key`."""
    line = headings[file].get(key)
    if line is None:
        raise LogError(f"{file} has no single heading for {key} — run `make index-check`")
    return line


def _extract(spec: IndexSpec, docs: Path, file: str, start: int) -> tuple[int, str]:
    """The entry at `start`, up to the line before the next heading. Returns (end, text)."""
    lines = _read(docs, file).split("\n")
    end = len(lines)
    for offset, line in enumerate(lines[start:], start=start + 1):
        if spec.heading.match(line):
            end = offset - 1
            break
    return end, "\n".join(lines[start - 1 : end]).rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="decisions", description=__doc__)
    parser.add_argument("--log", choices=sorted(LOGS), default="decisions")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--find", nargs="+", metavar="WORD", help="rows matching every word")
    group.add_argument("--show", metavar="KEY", help="print the entry itself, e.g. D-113")
    # Some index titles run to several thousand characters, so an unbounded --find costs what
    # this tool exists to avoid. Truncate by default; --full opts back in.
    parser.add_argument("--full", action="store_true", help="do not truncate matched titles")
    args = parser.parse_args(argv)

    spec = LOGS[args.log]
    try:
        texts = {name: _read(DOCS, name) for name in (spec.live, spec.archive)}
    except LogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rows = _rows(spec, texts[spec.live])
    headings = {name: _headings(text, spec.heading)[0] for name, text in texts.items()}
    if not rows:
        print(f"error: no index rows in {spec.live} — is the index block intact?", file=sys.stderr)
        return 2

    if args.find is not None:
        hits = _find(rows, args.find)
        if not hits:
            print(f"no match in {spec.live} for: {' '.join(args.find)}", file=sys.stderr)
            return 1
        try:
            for key, file, title in hits:
                cut = not args.full and len(title) > _TITLE_CAP
                shown = title[:_TITLE_CAP] + " …" if cut else title
                line = _line_of(headings, file, key)
                print(f"{key}  {file}:{line}  {shown}")
            # The range is what makes the hit actionable; without it the caller re-greps.
            if len(hits) == 1:
                end, _text = _extract(spec, DOCS, file, line)
                print(f"\nsed -n '{line},{end}p' docs/program/{file}")
        except LogError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0

    wanted = args.show.strip()
    for key, file, _title in rows:
        if key.lower() == wanted.lower():
            try:
                line = _line_of(headings, file, key)
                end, text = _extract(spec, DOCS, file, line)
            except LogError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(f"# {file}:{line}-{end}\n")
            print(text)
            return 0
    print(f"error: {wanted} is not in the {spec.live} index", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
