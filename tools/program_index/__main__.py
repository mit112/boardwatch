"""Entry point: `python -m tools.program_index`.

Exit codes: 0 the indexes are true, 1 they are not, 2 the check could not run.
It writes nothing. An index that could not be read has not passed: it has broken.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tools.program_index.index import SPECS, IndexSpec, check_index

DOCS = Path(__file__).resolve().parents[2] / "docs" / "program"


def _run(spec: IndexSpec, docs: Path) -> tuple[str, ...]:
    live, archive = docs / spec.live, docs / spec.archive
    # `encoding="utf-8"` is load-bearing, not hygiene. `read_text()` with no encoding uses the
    # locale's, which is cp1252 on a Windows runner — and the decision headings are matched on
    # `## D-113 — `, whose em-dash then decodes to mojibake. The gate did not report "cannot
    # read"; it reported every one of 114 index rows as having no heading, which reads like a
    # corrupt index rather than a corrupt decoder.
    return check_index(
        spec, live.read_text(encoding="utf-8"), archive.read_text(encoding="utf-8")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="program_index", description=__doc__)
    parser.add_argument("--docs", type=Path, default=DOCS, help="directory holding the logs")
    args = parser.parse_args(argv)

    wrong = False
    for spec in SPECS:
        try:
            errors = _run(spec, args.docs)
        except OSError as exc:
            print(f"program-index: FAILED, {exc}", file=sys.stderr)
            return 2

        if not errors:
            print(f"{spec.live}: index is current")
            continue
        wrong = True
        print(f"{spec.live}: {len(errors)} problem(s) to fix by hand", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
