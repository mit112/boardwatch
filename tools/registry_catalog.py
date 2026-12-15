"""T392: build the bundled board catalog from open-jobs' CC0 board list.

A maintainer tool, run before a release; no user command reaches it. `registry/companies.yaml` holds
37 curated boards, so a new user's `init` search covers 37. open-jobs (elliottdehn/open-jobs, CC0
1.0, shut down 2026-10-10) published `slugs.json`, the live boards its crawler ran. Five of its
providers take boardwatch's slugs one to one: Greenhouse, Workable, Ashby, Lever, SmartRecruiters.

Jibe entries are already hosts. Eightfold entries become hosts under `.eightfold.ai`.

1. `load_source` checks the pinned sha256 and keeps these seven providers' slugs, each normalized
   the provider's own way, without the curated boards. A board is its provider and case-folded
   slug: `Abridge` and `abridge` are one board.
2. `probe` asks each board through boardwatch's own provider and `Fetcher`, so the per-host pacing
   is the scan's. One worker per provider: `Fetcher` serializes a host, so more would only queue.
   Every result is appended to a checkpoint file at once, and a rerun skips what it holds. A
   board whose name lookup could not be made (throttled) is `failed`, so `--retry-failed` asks
   it again, as it does a `live` board recorded with no name. Ctrl-C and the nightly's window
   stop every worker after its board in flight.
3. `entry_for` keeps a board that answered with at least one posting AND whose own ATS states its
   employer's name (`lanes.common_crawl.stated_employer_name`, D-711), a page title checked again
   against today's `title_names_slug` when the catalog is built. A board with no stated name is
   left out, never named after its slug: `companies add` stores the catalog name, and a wrong
   name merges two employers' postings into one identity (`derive_employer_name`).
4. `write_catalog` replaces `src/boardwatch/registry/catalog.json.gz` whole, apart from
   `companies.yaml`; `write` refuses a checkpoint that is missing or holds no probe.

The probe is about 19k boards over a few hosts and runs for hours. It refuses 01:45-06:00 (the
nightly and the Immich backup), at start and before each board, and `--limit` measures the rate
on a few boards first.

    python -m tools.registry_catalog probe [--limit N] [--checkpoint PATH] [--source PATH]
    python -m tools.registry_catalog write [--checkpoint PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from boardwatch.core.models import BoardRequest
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import load_settings
from boardwatch.lanes.common_crawl import (
    TITLE_PAGES,
    _compact,
    stated_employer_name,
    title_names_slug,
)
from boardwatch.providers.base import Provider
from boardwatch.providers.eightfold import EightfoldProvider
from boardwatch.providers.jibe import JibeProvider
from boardwatch.providers.registry import slug_normalizer_map
from boardwatch.registry.loader import CATALOG_PROVIDERS, load_catalog
from boardwatch.scan.coordinator import default_providers

#: open-jobs' last commit, and the sha256 of `slugs.json` at it (read 2026-12-04).
SOURCE_COMMIT = "6f47bc050c9536c59ac771ca14aa507a25253348"
SOURCE_URL = (
    f"https://raw.githubusercontent.com/elliottdehn/open-jobs/{SOURCE_COMMIT}/slugs.json"
)
SOURCE_SHA256 = "0c370f36f7508539668eacd54e89cd11cb232101dc17aeb0855d9e4269a6b232"
SOURCE_LABEL = f"open-jobs slugs.json @ {SOURCE_COMMIT[:7]} (CC0 1.0)"

PROVIDERS = tuple(sorted(CATALOG_PROVIDERS))
_EIGHTFOLD_TENANT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)

REPO = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO / "src" / "boardwatch" / "registry" / "catalog.json.gz"
DEFAULT_CHECKPOINT = REPO / ".agent" / "registry-catalog" / "probes.jsonl"

NIGHTLY_WINDOW = ((1, 45), (6, 0))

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
    title_rechecked: bool = False


# ------------------------------------------------------------------------------- the source


def _as_is(slug: str) -> str:
    return slug


def _board(provider: str, slug: str) -> tuple[str, str]:
    """A board's identity: the catalog providers ignore a slug's case."""
    return provider, slug.casefold()


def load_source(
    raw: bytes, curated: Iterable[tuple[str, str]], *, sha256: str = SOURCE_SHA256
) -> dict[str, list[str]]:
    """Catalog slugs normalized and deduplicated in source order, with curated boards out."""
    digest = hashlib.sha256(raw).hexdigest()
    if digest != sha256:
        raise SourceMismatchError(f"slugs.json sha256 {digest}, expected {sha256}")
    ats = json.loads(raw)["ats"]
    normalizers = slug_normalizer_map()
    skip = {_board(provider, slug) for provider, slug in curated}
    queues: dict[str, list[str]] = {}
    for provider in PROVIDERS:
        normalize = normalizers.get(provider, _as_is)
        seen: set[tuple[str, str]] = set()
        queue: list[str] = []
        for value in ats.get(provider, []):
            if not isinstance(value, str) or not value.strip():
                continue
            value = value.strip()
            if provider == "eightfold":
                if _EIGHTFOLD_TENANT.fullmatch(value) is None:
                    continue
                value = f"{value}.eightfold.ai"
            try:
                slug = normalize(value)
            except ValueError:
                continue
            if (board := _board(provider, slug)) in seen or board in skip:
                continue
            seen.add(board)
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
    name_of: Callable[..., str | None] = stated_employer_name,
) -> Probe:
    """One board through the real provider. A failure is an outcome, never an exception: a
    crawled slug is third-party input, and one bad board must not end a probe of hours. A
    name lookup that could not be made fails the board too, so a retry asks it again."""
    checked = today.isoformat()
    request = BoardRequest(
        provider=provider.name, slug=slug, url=provider.board_url(slug),
        detail_budget=DETAIL_BUDGET,
    )
    try:
        if isinstance(provider, EightfoldProvider):
            snapshot = provider.fetch_board(fetcher, request, sample_listing=True)
        elif isinstance(provider, JibeProvider):
            snapshot = provider.fetch_board(fetcher, request, require_own_host=True)
        else:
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
    if isinstance(provider, EightfoldProvider):
        observed = len(snapshot.listed_ids - {""})
        if (
            observed > count or bool(observed) != bool(count)
            or (snapshot.board_reported_total is None and snapshot.status != "complete")
        ):
            return Probe(provider.name, slug, "failed", checked=checked)
    if count < 1:
        return Probe(provider.name, slug, "empty", checked=checked)
    try:
        name = name_of(provider.name, slug, postings, fetcher)
    except Exception:
        return Probe(provider.name, slug, "failed", checked=checked)
    return Probe(provider.name, slug, "live", count, name, checked)


def _parse_checkpoint_line(line: str) -> Probe:
    return Probe(**json.loads(line))


def read_checkpoint(path: Path) -> list[Probe]:
    if not path.exists():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    probes = []
    for index, line in enumerate(lines):
        try:
            probes.append(_parse_checkpoint_line(line))
        except (ValueError, TypeError):
            if index != len(lines) - 1:
                raise
            # Only the final line may be a crash's torn write; dropping it loses just that
            # board's probe. An interior malformed line is corruption and still rejects.
            break
    return probes


def _truncate_torn_tail(path: Path) -> None:
    """Drop a malformed final line a crash left mid-write, and newline-terminate a complete
    final line, so `probe` can append the next record on its own line."""
    if not path.exists():
        return
    raw = path.read_bytes()
    if not raw.strip():
        return
    lines = raw.split(b"\n")
    keep = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if not lines[index].strip():
            continue
        try:
            _parse_checkpoint_line(lines[index].decode("utf-8"))
        except (ValueError, TypeError):
            keep = index
        break
    else:
        return
    body = b"\n".join(lines[:keep])
    if body and not body.endswith(b"\n"):
        body += b"\n"
    if body != raw:
        path.write_bytes(body)


def _title_recheck_queues(
    queues: Mapping[str, Sequence[str]], probes: list[Probe]
) -> dict[str, list[str]]:
    allowed = {_board(provider, slug) for provider, slugs in queues.items() for slug in slugs}
    targets: dict[str, list[str]] = {}
    for result in latest_probes(probes):
        if (
            result.provider in TITLE_PAGES and not result.title_rechecked
            and _board(result.provider, result.slug) in allowed
            and result.name and _compact(result.name) != _compact(result.slug)
            and entry_for(result) is not None
        ):
            targets.setdefault(result.provider, []).append(result.slug)
    return targets


def _retry_candidate(result: Probe) -> bool:
    """A board `--retry-failed` asks again: a failed probe, or a `live` board recorded with
    no employer's name (some were throttled before the name read). `dead` and `empty` are
    answers, not failures to retry."""
    return result.outcome == "failed" or (result.outcome == "live" and not result.name)


def probe(
    queues: Mapping[str, Sequence[str]],
    providers: Mapping[str, Provider],
    fetcher: Fetcher,
    checkpoint: Path,
    *,
    limit: int | None = None,
    today: date | None = None,
    retry_failed: bool = False,
    recheck_names: bool = False,
    clock: Callable[[], datetime] = datetime.now,
) -> list[Probe]:
    """Probe every queued board not already in `checkpoint`, one worker per provider, appending
    each result as it lands. `limit` caps the boards probed per provider in this call.
    `retry_failed` probes again a board whose latest result is `failed` (a throttled host) or
    `live` with no employer's name; the newer line wins when the catalog is built.
    `recheck_names` probes previously admitted Ashby and Lever title candidates and keeps
    their prior results when a fresh request fails.

    Every worker stops before its next board once the nightly's window opens (by `clock`) or
    the caller is interrupted; the board in flight finishes and is checkpointed."""
    day = today or datetime.now(UTC).date()
    saved = read_checkpoint(checkpoint)
    _truncate_torn_tail(checkpoint)
    latest: dict[tuple[str, str], Probe] = {(p.provider, p.slug): p for p in saved}
    done = {
        key for key, result in latest.items()
        if not retry_failed or not _retry_candidate(result)
    }
    if recheck_names:
        queues = _title_recheck_queues(queues, saved)
        done.clear()
        print("Title rechecks", {name: len(slugs) for name, slugs in queues.items()}, flush=True)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    stop = threading.Event()
    results: list[Probe] = []

    def work(name: str) -> None:
        todo = [s for s in queues[name] if (name, s) not in done]
        started = time.monotonic()
        batch = todo[:limit] if limit is not None else todo
        for slug in batch:
            if not stop.is_set() and _in_nightly_window(clock()):
                stop.set()
                print("stopping: 01:45-06:00 is the nightly's window", file=sys.stderr, flush=True)
            if stop.is_set():
                return
            result = probe_one(providers[name], fetcher, slug, day)
            if recheck_names and result.outcome != "failed":
                result = replace(result, title_rechecked=True)
            with lock:
                # A timeout gives no title or redirect evidence. Keep the old entry eligible
                # for rechecking, while recording the failed attempt in the run summary.
                if not recheck_names or result.title_rechecked:
                    with checkpoint.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")
                results.append(result)
        if batch:
            seconds = time.monotonic() - started
            print(f"{name}: {len(batch)} boards in {seconds:.0f} s "
                  f"({seconds / len(batch):.2f} s a board)", flush=True)

    with ThreadPoolExecutor(max_workers=max(len(queues), 1)) as pool:
        futures = [pool.submit(work, name) for name in queues]
        try:
            for future in futures:
                future.result()
        except BaseException:
            # Ctrl-C lands here; without the event the pool's exit would wait for every queue.
            stop.set()
            raise
    return results


# ------------------------------------------------------------------------------ the catalog


def entry_for(result: Probe) -> dict[str, Any] | None:
    """A catalog entry, or None: not live, no posting, or no name its own ATS states. A page
    title's name is checked again with today's guard: the checkpoint may predate it."""
    if result.outcome != "live" or result.postings < 1 or not result.name:
        return None
    if result.provider in TITLE_PAGES and not title_names_slug(result.name, result.slug):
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
    skip = {_board(provider, slug) for provider, slug in curated}
    entries = [
        entry for result in latest_probes(probes)
        if _board(result.provider, result.slug) not in skip
        and (entry := entry_for(result)) is not None
    ]
    entries.sort(key=lambda e: (e["name"].casefold(), e["provider"], e["slug"]))
    return {
        "generated_at": generated_at,
        "source": SOURCE_LABEL,
        "source_sha256": SOURCE_SHA256,
        "boards": entries,
    }


def write_catalog(path: Path, catalog: Mapping[str, Any]) -> None:
    """Replace `path` whole, through a sibling temp file, so an interrupted write never leaves
    a truncated catalog."""
    body = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # `mtime=0` and `GzipFile`'s fixed header: the same catalog always writes the same bytes on
    # every Python (`gzip.compress`'s OS byte differs between 3.12 and 3.13), so a rebuild with
    # no change is no diff and the generalization pin can hold.
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, compresslevel=9, mtime=0) as out:
        out.write(body.encode("utf-8"))
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_bytes(buffer.getvalue())
    os.replace(temp, path)


def latest_probes(probes: Iterable[Probe]) -> list[Probe]:
    """One probe per board. A retried slug counts once, as its retry read it. Of a board's two
    spellings (`Abridge`, `abridge`), the one that makes an entry stands, else the lowercase."""
    latest: dict[tuple[str, str], Probe] = {}
    for result in probes:
        latest[(result.provider, result.slug)] = result
    boards: dict[tuple[str, str], Probe] = {}
    for result in latest.values():
        held = boards.get(board := _board(result.provider, result.slug))
        if held is None or _preference(result) > _preference(held):
            boards[board] = result
    return list(boards.values())


def _preference(result: Probe) -> tuple[bool, bool, bool]:
    return (
        result.title_rechecked,
        entry_for(result) is not None,
        result.slug == result.slug.casefold(),
    )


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
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--retry-failed", action="store_true",
                      help="Probe failed and unnamed live boards again.")
    mode.add_argument("--recheck-names", action="store_true",
                      help="Recheck older Ashby and Lever titles that differ from their slugs.")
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
        if not probes:
            # A typo in `--checkpoint` would otherwise replace the shipped catalog with nothing.
            print(f"refusing: {args.checkpoint} holds no probes", file=sys.stderr)
            return 2
        catalog = build_catalog(
            probes, _curated(), generated_at=max((p.checked for p in probes), default="")
        )
        write_catalog(args.out, catalog)
        for provider, counts in sorted(census(probes).items()):
            print(provider, dict(counts))
        print(f"wrote {len(catalog['boards'])} boards to {args.out}")
        return 0

    if _in_nightly_window(datetime.now()):
        print("refusing: 01:45-06:00 is the nightly's window", file=sys.stderr)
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
    try:
        results = probe(
            queues, default_providers(), Fetcher(settings), args.checkpoint, limit=args.limit,
            retry_failed=args.retry_failed, recheck_names=args.recheck_names,
        )
    except KeyboardInterrupt:
        print(f"interrupted: {args.checkpoint} holds every finished board", file=sys.stderr)
        return 130
    elapsed = time.monotonic() - started
    for provider, counts in sorted(census(results).items()):
        print(provider, dict(counts))
    print(f"probed {len(results)} boards in {elapsed:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
