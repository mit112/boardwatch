"""Plan the detail-body drain against the frozen pre-hidden-text converter."""

from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import zlib
from collections import Counter
from collections.abc import Sequence
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from boardwatch.cli.postings_cmd import _REPARSERS, _exact_body_digest
from boardwatch.core.normalize import content_hash
from tests.unit.html_text_v0 import html_to_text_v0


def make_plan(
    database: Path, provider: str,
) -> tuple[dict[int, tuple[str, str]], Counter[str]]:
    reparse = _REPARSERS[provider]
    module = importlib.import_module(f"boardwatch.providers.{provider}")
    plan: dict[int, tuple[str, str]] = {}
    counts: Counter[str] = Counter()
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT p.id, p.content_hash, b.raw, b.body FROM postings p "
            "JOIN companies c ON c.id = p.company_id JOIN posting_blobs b ON b.posting_id = p.id "
            "WHERE c.provider = ?",
            (provider,),
        )
        for posting_id, old_hash, raw_blob, body_blob in rows:
            counts["scanned"] += 1
            try:
                raw = json.loads(zlib.decompress(raw_blob)) if raw_blob is not None else None
                if not isinstance(raw, dict):
                    counts["unusable"] += 1
                    continue
                stored = zlib.decompress(body_blob).decode()
                after = reparse(raw)
                if not after:
                    counts["unusable"] += 1
                    continue
                with ExitStack() as baseline:
                    baseline.enter_context(patch.object(module, "html_to_text", html_to_text_v0))
                    if hasattr(module, "unescape_html_field"):
                        baseline.enter_context(
                            patch.object(module, "unescape_html_field", lambda value: value)
                        )
                    before = reparse(raw)
            except (AttributeError, KeyError, TypeError, ValueError, zlib.error):
                counts["unusable"] += 1
                continue
            if before == stored:
                counts["baseline_match"] += 1
                if content_hash(after) != old_hash:
                    plan[posting_id] = (_exact_body_digest(stored), _exact_body_digest(after))
            elif after == stored:
                counts["already_current"] += 1
            else:
                counts["baseline_mismatch"] += 1
    counts["planned"] = len(plan)
    return plan, counts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="SQLite store to read.")
    parser.add_argument("--provider", required=True, choices=sorted(_REPARSERS))
    parser.add_argument("--out", required=True, type=Path, help="New plan file to write.")
    args = parser.parse_args(argv)
    plan, counts = make_plan(args.db, args.provider)
    with args.out.open("x", encoding="utf-8") as handle:
        json.dump({"provider": args.provider, "rows": plan}, handle, indent=2)
        handle.write("\n")
    print(args.provider, dict(sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
