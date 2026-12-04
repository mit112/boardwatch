"""T392: build the bundled board catalog from open-jobs' CC0 board list.

A maintainer tool, run before a release; no user command reaches it. `registry/companies.yaml` holds
37 curated boards, so a new user's `init` search covers 37. open-jobs (elliottdehn/open-jobs, CC0
1.0, shut down 2026-10-10) published `slugs.json`, the live boards its crawler ran. Five of its
providers take boardwatch's slugs one to one: Greenhouse, Workable, Ashby, Lever, SmartRecruiters.

1. `load_source` checks the pinned sha256 and keeps those five providers' slugs, each normalized
   the provider's own way, without the curated boards.
2. `probe` asks each board through boardwatch's own provider and `Fetcher`, so the per-host pacing
   is the scan's. One worker per provider: `Fetcher` serializes a host, so more would only queue.
   Every result is appended to a checkpoint file at once, and a rerun skips what it holds.
3. `entry_for` keeps a board that answered with at least one posting AND whose own ATS states its
   employer's name (`lanes.common_crawl.employer_name`, D-711). A board with no stated name is
   left out, never named after its slug: `companies add` stores the catalog name, and a wrong
   name merges two employers' postings into one identity (`derive_employer_name`).
4. `write_catalog` writes `src/boardwatch/registry/catalog.json.gz`, apart from `companies.yaml`.

The probe is about 19k boards over a few hosts and runs for hours. It refuses 02:00-05:30 (the
nightly and the Immich backup), and `--limit` measures the rate on a few boards first.

    python -m tools.registry_catalog probe [--limit N] [--checkpoint PATH] [--source PATH]
    python -m tools.registry_catalog write [--checkpoint PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from boardwatch.core.models import BoardRequest
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import load_settings
from boardwatch.lanes.common_crawl import employer_name
from boardwatch.providers.base import Provider
from boardwatch.providers.registry import slug_normalizer_map
from boardwatch.registry.loader import load_catalog
from boardwatch.scan.coordinator import default_providers

#: open-jobs' last commit, and the sha256 of `slugs.json` at it (read 2026-12-04).
SOURCE_COMMIT = "6f47bc050c9536c59ac771ca14aa507a25253348"
SOURCE_URL = (
    f"https://raw.githubusercontent.com/elliottdehn/open-jobs/{SOURCE_COMMIT}/slugs.json"
)
SOURCE_SHA256 = "0c370f36f7508539668eacd54e89cd11cb232101dc17aeb0855d9e4269a6b232"
SOURCE_LABEL = f"open-jobs slugs.json @ {SOURCE_COMMIT[:7]} (CC0 1.0)"

#: The five providers whose open-jobs slug is boardwatch's slug.
PROVIDERS = ("greenhouse", "workable", "ashby", "lever", "smartrecruiters")

REPO = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO / "src" / "boardwatch" / "registry" / "catalog.json.gz"
DEFAULT_CHECKPOINT = REPO / ".agent" / "registry-catalog" / "probes.jsonl"

NIGHTLY_WINDOW = ((2, 0), (5, 30))

#: Detail reads per board. The catalog needs a count and a name, not bodies; SmartRecruiters
#: states its company only on a detail, so one, and no provider reads more than it needs.
DETAIL_BUDGET = 1

Outcome = Literal["live", "empty", "dead", "failed"]


class SourceMismatchError(ValueError):
    """The downloaded list is not the pinned one."""


@dataclass(frozen=True)
class Probe:
    provider: str
    slug: str
    outcome: Outcome
    postings: int = 0
    name: str | None = None
    checked: str = ""


# ------------------------------------------------------------------------------- the source


def _as_is(slug: str) -> str:
    return slug


def load_source(
    raw: bytes, curated: Iterable[tuple[str, str]], *, sha256: str = SOURCE_SHA256
) -> dict[str, list[str]]:
    """The five providers' slugs, normalized, deduplicated in source order, curated ones out."""
    digest = hashlib.sha256(raw).hexdigest()
    if digest != sha256:
        raise SourceMismatchError(f"slugs.json sha256 {digest}, expected {sha256}")
    ats = json.loads(raw)["ats"]
    normalizers = slug_normalizer_map()
    skip = set(curated)
    queues: dict[str, list[str]] = {}
    for provider in PROVIDERS:
        normalize = normalizers.get(provider, _as_is)
        seen: set[str] = set()
        queue: list[str] = []
        for value in ats.get(provider, []):
            if not isinstance(value, str) or not value.strip():
                continue
            slug = normalize(value.strip())
            if slug in seen or (provider, slug) in skip:
                continue
            seen.add(slug)
            queue.append(slug)
        queues[provider] = queue
    return queues


def fetch_source(url: str = SOURCE_URL) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (a pinned https URL)
        body: bytes = response.read()
    return body


# -------------------------------------------------------------------------------- the probe


def probe_one(
    provider: Provider, fetcher: Fetcher, slug: str, today: date,
    name_of: Callable[..., str | None] = employer_name,
) -> Probe:
    """One board through the real provider. A failure is an outcome, never an exception: a
    crawled slug is third-party input, and one bad board must not end a probe of hours."""
    checked = today.isoformat()
    request = BoardRequest(
        provider=provider.name, slug=slug, url=provider.board_url(slug),
        detail_budget=DETAIL_BUDGET,
    )
    try:
        snapshot = provider.fetch_board(fetcher, request)
    except Exception:
        return Probe(provider.name, slug, "failed", checked=checked)
    if snapshot.status == "failed":
        return Probe(provider.name, slug, "dead" if snapshot.dead else "failed", checked=checked)
    postings = snapshot.postings
    count = (
        snapshot.board_reported_total
        if snapshot.board_reported_total is not None
        else max(len(postings), len(snapshot.listed_ids))
    )
    if count < 1:
        return Probe(provider.name, slug, "empty", checked=checked)
    name = name_of(provider.name, slug, postings, fetcher)
    return Probe(provider.name, slug, "live", count, name, checked)


def read_checkpoint(path: Path) -> list[Probe]:
    if not path.exists():
        return []
    probes = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            probes.append(Probe(**json.loads(line)))
    return probes


def probe(
    queues: Mapping[str, Sequence[str]],
    providers: Mapping[str, Provider],
    fetcher: Fetcher,
    checkpoint: Path,
    *,
    limit: int | None = None,
    today: date | None = None,
    retry_failed: bool = False,
) -> list[Probe]:
    """Probe every queued board not already in `checkpoint`, one worker per provider, appending
    each result as it lands. `limit` caps the boards probed per provider in this call.
    `retry_failed` probes again a board whose latest result is `failed` (a throttled host);
    the newer line wins when the catalog is built."""
    day = today or datetime.now(UTC).date()
    latest = {(p.provider, p.slug): p.outcome for p in read_checkpoint(checkpoint)}
    done = {key for key, outcome in latest.items() if not (retry_failed and outcome == "failed")}
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    results: list[Probe] = []

    def work(name: str) -> None:
        todo = [s for s in queues[name] if (name, s) not in done]
        started = time.monotonic()
        batch = todo[:limit] if limit is not None else todo
        for slug in batch:
            result = probe_one(providers[name], fetcher, slug, day)
            with lock, checkpoint.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")
                results.append(result)
        if batch:
            seconds = time.monotonic() - started
            print(f"{name}: {len(batch)} boards in {seconds:.0f} s "
                  f"({seconds / len(batch):.2f} s a board)", flush=True)

    with ThreadPoolExecutor(max_workers=max(len(queues), 1)) as pool:
        for future in [pool.submit(work, name) for name in queues]:
            future.result()
    return results


# ------------------------------------------------------------------------------ the catalog


def entry_for(result: Probe) -> dict[str, Any] | None:
    """A catalog entry, or None: not live, no posting, or no name its own ATS states."""
    if result.outcome != "live" or result.postings < 1 or not result.name:
        return None
    return {
        "name": result.name,
        "provider": result.provider,
        "slug": result.slug,
        "postings": result.postings,
        "checked": result.checked,
    }


def build_catalog(
    probes: Iterable[Probe], curated: Iterable[tuple[str, str]], *, generated_at: str
) -> dict[str, Any]:
    """The file's content. The latest probe of a board wins; a curated board never appears."""
    skip = set(curated)
    entries = [
        entry for result in latest_probes(probes)
        if (result.provider, result.slug) not in skip and (entry := entry_for(result)) is not None
    ]
    entries.sort(key=lambda e: (e["name"].casefold(), e["provider"], e["slug"]))
    return {
        "generated_at": generated_at,
        "source": SOURCE_LABEL,
        "source_sha256": SOURCE_SHA256,
        "boards": entries,
    }


def write_catalog(path: Path, catalog: Mapping[str, Any]) -> None:
    body = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # `mtime=0`: the same catalog always writes the same bytes, so a rebuild with no change is
    # no diff and the generalization pin can hold.
    path.write_bytes(gzip.compress(body.encode("utf-8"), compresslevel=9, mtime=0))


def latest_probes(probes: Iterable[Probe]) -> list[Probe]:
    """Each board's newest probe: a retried board counts once, as its retry read it."""
    latest: dict[tuple[str, str], Probe] = {}
    for result in probes:
        latest[(result.provider, result.slug)] = result
    return list(latest.values())


def census(probes: Iterable[Probe]) -> dict[str, Counter[str]]:
    """Per provider, over each board's newest probe: each outcome, and live boards left out for
    having no stated name."""
    out: dict[str, Counter[str]] = {}
    for result in latest_probes(probes):
        counts = out.setdefault(result.provider, Counter())
        counts[result.outcome] += 1
        if result.outcome == "live" and not result.name:
            counts["live_unnamed"] += 1
    return out


# ------------------------------------------------------------------------------------- main


def _in_nightly_window(now: datetime) -> bool:
    (h0, m0), (h1, m1) = NIGHTLY_WINDOW
    return (h0, m0) <= (now.hour, now.minute) < (h1, m1)


def _curated() -> set[tuple[str, str]]:
    return {(e.provider, e.slug) for e in load_catalog()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("probe", help="Probe the boards; resumes from the checkpoint.")
    run.add_argument("--limit", type=int, default=None, help="Boards per provider this call.")
    run.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    run.add_argument("--source", type=Path, default=None, help="A local copy of slugs.json.")
    run.add_argument("--retry-failed", action="store_true", help="Probe failed boards again.")
    run.add_argument("--provider", action="append", choices=PROVIDERS, default=None,
                     help="Only these providers (repeatable).")
    run.add_argument("--delay", type=float, default=None,
                     help="Seconds between requests to one host (default: the setting).")
    write = sub.add_parser("write", help="Write the catalog from the checkpoint.")
    write.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    write.add_argument("--out", type=Path, default=CATALOG_PATH)
    args = parser.parse_args(argv)

    if args.command == "write":
        probes = read_checkpoint(args.checkpoint)
        catalog = build_catalog(
            probes, _curated(), generated_at=max((p.checked for p in probes), default="")
        )
        write_catalog(args.out, catalog)
        for provider, counts in sorted(census(probes).items()):
            print(provider, dict(counts))
        print(f"wrote {len(catalog['boards'])} boards to {args.out}")
        return 0

    if _in_nightly_window(datetime.now()):
        print("refusing: 02:00-05:30 is the nightly's window", file=sys.stderr)
        return 2
    raw = args.source.read_bytes() if args.source else fetch_source()
    queues = load_source(raw, _curated())
    if args.provider:
        queues = {p: q for p, q in queues.items() if p in args.provider}
    print({p: len(q) for p, q in queues.items()}, flush=True)
    settings = load_settings()
    if args.delay is not None:
        settings = settings.model_copy(update={"per_host_delay_seconds": args.delay})
    started = time.monotonic()
    results = probe(
        queues, default_providers(), Fetcher(settings), args.checkpoint, limit=args.limit,
        retry_failed=args.retry_failed,
    )
    elapsed = time.monotonic() - started
    for provider, counts in sorted(census(results).items()):
        print(provider, dict(counts))
    print(f"probed {len(results)} boards in {elapsed:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
