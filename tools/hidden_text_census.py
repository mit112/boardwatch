"""T387: count the text postings hide from their readers. Read-only; changes no verdict or rank.

`core/html_text.py` drops only `<script>` and `<style>`, so text a browser never shows reaches the
eligibility detectors, the judge and tailoring. This census measures how much, so T388 can decide
which hidden classes `html_to_text` should drop.

For every open posting from an HTML-bodied provider it walks the stored provider payload
(`posting_blobs.raw`, T364), parses every string that holds markup, and records each outermost
element a reader is not shown, by class. An excerpt REACHES the body when the leaf it came from is
part of the stored body and `html_to_text` itself emits the excerpt's text more often than the
page shows it: hiddenness is this walker's reading, reach is the production function's. It also
counts zero-width, bidi and tag characters in the stored body, and, for each posting whose body
carries hidden text, which eligibility requirement spans on its current version quote text no
reader sees (inside a hidden excerpt and nowhere in the visible text).

The indeed lane keeps no description in its payload (`lanes/indeed.py`), so only its body's
characters are counted. Do not run it between 02:00 and 05:30, when the nightly writes the store.

    python -m tools.hidden_text_census [--data-dir DIR] [--workers N] [--json PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from selectolax.parser import HTMLParser, Node
from sqlalchemy import Connection, Engine, bindparam, text

from boardwatch.core.html_text import _BLOCK_TAGS, _DROP_TAGS, html_to_text
from boardwatch.core.settings import load_settings
from boardwatch.store.db import get_readonly_engine, require_current_schema, schema_chain

#: The providers whose body is made from HTML (ticket T387), plus the indeed lane.
PROVIDERS = (
    "greenhouse", "ashby", "lever", "workable", "smartrecruiters", "workday", "eightfold",
    "oraclehcm", "phenom", "jibe", "apple", "amazon", "indeed",
)
STYLE_CLASSES = (
    "display_none", "visibility_hidden", "opacity_0", "font_size_0", "color_transparent",
    "zero_clip", "off_page", "zero_height_overflow",
)
HIDDEN_CLASSES = (
    "hidden_attr", "aria_hidden", *STYLE_CLASSES, "noscript", "template", "comment",
)
UNICODE_CLASSES = ("zero_width_in_word", "bidi_control", "tag_character")
NIGHTLY_WINDOW = ((2, 0), (5, 30))

_UNICODE = {
    "zero_width_in_word": re.compile(r"(?<=\w)[​‌‍⁠﻿](?=\w)"),
    "bidi_control": re.compile(r"[‪-‮⁦-⁩]"),
    "tag_character": re.compile(r"[\U000e0000-\U000e007f]"),
}
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_NUMBER = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))([a-z%]*)$")
_TAG = re.compile(r"<[a-zA-Z!/][^>]*>")
_EXCERPT_CHARS = 400


@dataclass(frozen=True)
class Excerpt:
    classes: tuple[str, ...]
    tag: str
    text: str


@dataclass(frozen=True)
class PostingCensus:
    has_html: bool
    raw_classes: frozenset[str]
    reach_excerpts: tuple[Excerpt, ...]
    visible: str

    @property
    def reach_classes(self) -> frozenset[str]:
        return frozenset(c for e in self.reach_excerpts for c in e.classes)


def _normalize(value: str) -> str:
    return " ".join(value.split())


def _length(value: str) -> float | None:
    """A CSS number with an optional unit, in its own unit; None when it is not one."""
    match = _NUMBER.match(value.strip())
    return float(match.group(1)) if match else None


def _declarations(style: str) -> dict[str, str]:
    """Property -> value, read the way a browser does: comments out, case folded, last wins."""
    out: dict[str, str] = {}
    for declaration in _CSS_COMMENT.sub("", style).lower().split(";"):
        name, sep, value = declaration.partition(":")
        if sep:
            out[name.strip()] = value.replace("!important", "").strip()
    return out


def style_classes(style: str) -> frozenset[str]:
    d = _declarations(style)
    found: set[str] = set()
    if d.get("display") == "none":
        found.add("display_none")
    if d.get("visibility") in ("hidden", "collapse"):
        found.add("visibility_hidden")
    if _length(d.get("opacity", "")) == 0:
        found.add("opacity_0")
    if _length(d.get("font-size", "")) == 0:
        found.add("font_size_0")
    if d.get("color") == "transparent":
        found.add("color_transparent")
    clip = d.get("clip", "")
    if clip.startswith("rect(") and all(
        _length(v) == 0 for v in re.split(r"[\s,]+", clip[5:].rstrip(")").strip())
    ):
        found.add("zero_clip")
    clip_path = d.get("clip-path", "")
    inset = _length(clip_path[6:].rstrip(")")) if clip_path.startswith("inset(") else None
    if clip_path.endswith("%)") and inset is not None and inset >= 50:
        found.add("zero_clip")
    if any(
        (n := _length(d.get(prop, ""))) is not None and n <= -999
        for prop in ("left", "top", "right", "text-indent", "margin-left")
    ):
        found.add("off_page")
    zero_height = any(_length(d.get(p, "")) == 0 for p in ("height", "max-height"))
    if zero_height and "hidden" in (d.get("overflow"), d.get("overflow-y")):
        found.add("zero_height_overflow")
    return frozenset(found)


def _element_classes(node: Node) -> tuple[str, ...]:
    if node.tag in ("noscript", "template"):
        return (str(node.tag),)
    attrs = node.attributes
    found: list[str] = []
    if "hidden" in attrs:
        found.append("hidden_attr")
    if (attrs.get("aria-hidden") or "").strip().lower() == "true":
        found.append("aria_hidden")
    styled = style_classes(attrs.get("style") or "")
    found.extend(c for c in STYLE_CLASSES if c in styled)
    return tuple(found)


def _opening_tag(node: Node) -> str:
    attrs = " ".join(f'{k}="{v}"' if v is not None else k for k, v in node.attributes.items())
    return f"<{node.tag}{' ' + attrs if attrs else ''}>"[:200]


def _text(node: Node, parts: list[str]) -> None:
    """The subtree's text as `html_to_text` collects it, hidden or not."""
    child = node.child
    while child is not None:
        if child.tag == "-text":
            parts.append(child.text_content or "")
        elif child.tag not in _DROP_TAGS and child.tag != "_comment":
            block = child.tag in _BLOCK_TAGS
            parts.append(" " if block else "")
            _text(child, parts)
            parts.append(" " if block else "")
        child = child.next


def _walk(node: Node, excerpts: list[Excerpt], visible: list[str]) -> None:
    child = node.child
    while child is not None:
        tag = child.tag
        if tag == "-text":
            visible.append(child.text_content or "")
        elif tag == "_comment":
            comment = _normalize((child.html or "").removeprefix("<!--").removesuffix("-->"))
            if comment:
                excerpts.append(Excerpt(("comment",), "<!--", comment))
        elif tag not in _DROP_TAGS:
            classes = _element_classes(child)
            if classes:
                parts: list[str] = []
                _text(child, parts)
                if inner := _normalize("".join(parts)):
                    excerpts.append(Excerpt(classes, _opening_tag(child), inner))
            else:
                block = tag in _BLOCK_TAGS
                visible.append(" " if block else "")
                _walk(child, excerpts, visible)
                visible.append(" " if block else "")
        child = child.next


def scan_html(markup: str) -> tuple[list[Excerpt], str]:
    """Each outermost hidden element with text, and the page's visible text, whitespace-folded."""
    tree = HTMLParser(markup)
    root = tree.body if tree.body is not None else tree.root
    excerpts: list[Excerpt] = []
    visible: list[str] = []
    if root is not None:
        _walk(root, excerpts, visible)
    return excerpts, _normalize("".join(visible))


def unicode_counts(value: str) -> dict[str, int]:
    return {name: len(pattern.findall(value)) for name, pattern in _UNICODE.items()}


def _leaves(raw: Any) -> Iterator[str]:
    if isinstance(raw, str):
        yield raw
    elif isinstance(raw, dict):
        for value in raw.values():
            yield from _leaves(value)
    elif isinstance(raw, list):
        for value in raw:
            yield from _leaves(value)


def html_leaves(raw: Any) -> list[str]:
    """Every distinct string in the payload that holds markup, entity-escaped markup unescaped."""
    out: dict[str, None] = {}
    for leaf in _leaves(raw):
        if "&lt;" in leaf and not _TAG.search(leaf):
            leaf = html.unescape(leaf)
        if _TAG.search(leaf):
            out.setdefault(leaf)
    return list(out)


def census_posting(raw: Any, body: str) -> PostingCensus:
    folded_body = _normalize(body)
    raw_classes: set[str] = set()
    reach: list[Excerpt] = []
    visible: list[str] = []
    leaves = html_leaves(raw)
    for leaf in leaves:
        excerpts, shown = scan_html(leaf)
        visible.append(shown)
        raw_classes.update(c for e in excerpts for c in e.classes)
        emitted = _normalize(html_to_text(leaf))
        if not excerpts or emitted not in folded_body:
            continue
        reach.extend(e for e in excerpts if emitted.count(e.text) > shown.count(e.text))
    return PostingCensus(
        has_html=bool(leaves), raw_classes=frozenset(raw_classes),
        reach_excerpts=tuple(reach), visible=" ".join(visible),
    )


def hidden_spans(
    body: str, spans: Iterable[tuple[int, int]], census: PostingCensus
) -> list[tuple[int, int]]:
    """The spans whose quote sits inside a hidden excerpt and nowhere in the visible text."""
    out = []
    for start, end in spans:
        quote = _normalize(body[start:end])
        if (
            quote
            and quote not in census.visible
            and any(quote in e.text for e in census.reach_excerpts)
        ):
            out.append((start, end))
    return out


# --- The store pass ---------------------------------------------------------------------------

_BLOBS = text(
    "SELECT b.posting_id, b.raw, b.body FROM posting_blobs b WHERE b.posting_id IN :ids"
).bindparams(bindparam("ids", expanding=True))
_SPANS = text(
    "SELECT r.jd_locator_json, r.disposition, r.rule_id, v.body_text"
    " FROM posting_versions v"
    " JOIN eligibility_inputs i ON i.posting_version_id = v.id"
    " JOIN eligibility_evaluations e ON e.input_id = i.id"
    " JOIN eligibility_requirements r ON r.evaluation_id = e.id"
    " WHERE v.id = (SELECT max(id) FROM posting_versions WHERE posting_id = :pid)"
)


@dataclass
class BatchResult:
    counts: Counter[tuple[str, str]] = field(default_factory=Counter)
    # (sort key, provider, class, excerpt row) — the bottom-k sample, merged across batches.
    candidates: list[tuple[str, str, str, dict[str, Any]]] = field(default_factory=list)
    spans: list[dict[str, Any]] = field(default_factory=list)


_ENGINE: Engine | None = None
_SAMPLE_PER_GROUP = 10


def _init_worker(data_dir: Path) -> None:
    global _ENGINE
    _ENGINE = get_readonly_engine(data_dir)


def _key(seed: int, posting_id: int, index: int) -> str:
    return hashlib.sha256(f"{seed}:{posting_id}:{index}".encode()).hexdigest()


def _spans_of(conn: Connection, posting_id: int) -> tuple[str, list[tuple[int, int, str, str]]]:
    """The current version's body and its distinct (start, end, disposition, rule) spans."""
    body = ""
    seen: dict[tuple[int, int, str, str], None] = {}
    for locator, disposition, rule_id, version_body in conn.execute(_SPANS, {"pid": posting_id}):
        loc = json.loads(locator) if isinstance(locator, str) else locator
        body = str(version_body)
        if isinstance(loc, dict) and loc.get("field") == "body_text":
            start, end = loc["span"]
            seen.setdefault((int(start), int(end), str(disposition), str(rule_id)))
    return body, list(seen)


def _census_batch(rows: Sequence[tuple[int, str, bool]], seed: int) -> BatchResult:
    assert _ENGINE is not None
    meta = {pid: (provider, built) for pid, provider, built in rows}
    result = BatchResult()
    counts = result.counts
    groups: dict[tuple[str, str], list[tuple[str, str, str, dict[str, Any]]]] = {}
    with _ENGINE.connect() as conn:
        blobs = conn.execute(_BLOBS, {"ids": list(meta)}).all()
        for pid, raw_bytes, body_bytes in blobs:
            provider, built = meta[pid]
            raw = json.loads(zlib.decompress(raw_bytes)) if raw_bytes is not None else None
            body = zlib.decompress(body_bytes).decode("utf-8")
            counts[provider, "postings"] += 1
            for name, n in unicode_counts(body).items():
                if n:
                    counts[provider, f"body:{name}"] += 1
                    counts[provider, f"chars:{name}"] += n
            census = census_posting(raw, body)
            counts[provider, "with_html"] += census.has_html
            for cls in census.raw_classes:
                counts[provider, f"raw:{cls}"] += 1
            for cls in census.reach_classes:
                counts[provider, f"reach:{cls}"] += 1
            if not census.reach_excerpts:
                continue
            counts[provider, "reach:any"] += 1
            counts[provider, "excerpts"] += len(census.reach_excerpts)
            for i, e in enumerate(census.reach_excerpts):
                row = {
                    "provider": provider, "posting_id": pid, "classes": list(e.classes),
                    "tag": e.tag, "chars": len(e.text), "text": e.text[:_EXCERPT_CHARS],
                }
                group = groups.setdefault((provider, e.classes[0]), [])
                group.append((_key(seed, pid, i), provider, e.classes[0], row))
            version_body, spans = _spans_of(conn, pid)
            counts[provider, "spans"] += len(spans)
            counts[provider, "delivered_spans"] += len(spans) if built else 0
            by_offset = {(s, e): (d, r) for s, e, d, r in spans}
            for start, end in hidden_spans(version_body, list(by_offset), census):
                disposition, rule_id = by_offset[start, end]
                counts[provider, "spans_hidden"] += 1
                counts[provider, "spans_hidden_unmet"] += disposition == "unmet"
                counts[provider, "delivered_spans_hidden"] += built
                result.spans.append({
                    "provider": provider, "posting_id": pid, "rule_id": rule_id,
                    "disposition": disposition, "delivered": built,
                    "quote": version_body[start:end][:_EXCERPT_CHARS],
                })
    for group in groups.values():
        result.candidates.extend(sorted(group)[:_SAMPLE_PER_GROUP])
    return result


def _pick_sample(candidates: list[tuple[str, str, str, dict[str, Any]]], n: int) -> list[Any]:
    """Round-robin over providers; inside one, over classes; inside one class, by key."""
    by_provider: dict[str, dict[str, list[tuple[str, dict[str, Any]]]]] = {}
    for key, provider, cls, row in sorted(candidates):
        by_provider.setdefault(provider, {}).setdefault(cls, []).append((key, row))
    queues: dict[str, list[dict[str, Any]]] = {}
    for provider, classes in by_provider.items():
        queue = queues.setdefault(provider, [])
        for rank in range(_SAMPLE_PER_GROUP):
            queue.extend(rows[rank][1] for _, rows in sorted(classes.items()) if rank < len(rows))
    picked: list[Any] = []
    while len(picked) < n and any(queues.values()):
        for provider in sorted(queues):
            if queues[provider] and len(picked) < n:
                picked.append(queues[provider].pop(0))
    return picked


def run(
    data_dir: Path, *, workers: int, batch: int, seed: int, sample: int
) -> dict[str, Any]:
    require_current_schema(data_dir, schema_chain())
    engine = get_readonly_engine(data_dir)
    try:
        with engine.connect() as conn:
            rows = [
                (int(pid), str(provider), bool(built))
                for pid, provider, built in conn.execute(
                    text(
                        "SELECT p.id, c.provider, EXISTS (SELECT 1 FROM job_dispositions d"
                        "  WHERE d.job_id = p.job_id AND d.disposition = 'built')"
                        " FROM postings p JOIN companies c ON c.id = p.company_id"
                        " WHERE p.status = 'open' AND c.provider IN :providers ORDER BY p.id"
                    ).bindparams(bindparam("providers", expanding=True)),
                    {"providers": list(PROVIDERS)},
                )
            ]
    finally:
        engine.dispose()
    batches = [rows[i : i + batch] for i in range(0, len(rows), batch)]
    total = BatchResult()
    if workers <= 1:
        _init_worker(data_dir)
        assert _ENGINE is not None
        try:
            merge(total, (_census_batch(b, seed) for b in batches))
        finally:
            _ENGINE.dispose()
    else:
        with ProcessPoolExecutor(workers, initializer=_init_worker, initargs=(data_dir,)) as pool:
            merge(total, pool.map(_census_batch, batches, [seed] * len(batches)))
    providers: dict[str, dict[str, int]] = {}
    for (provider, metric), n in sorted(total.counts.items()):
        providers.setdefault(provider, {})[metric] = n
    return {
        "providers": providers,
        "sample": _pick_sample(total.candidates, sample),
        "hidden_spans": total.spans,
    }


def merge(total: BatchResult, results: Iterable[BatchResult]) -> None:
    for i, result in enumerate(results, 1):
        total.counts.update(result.counts)
        total.candidates.extend(result.candidates)
        total.spans.extend(result.spans)
        if i % 100 == 0:
            print(f"... {i} batches", file=sys.stderr, flush=True)


def _report(result: dict[str, Any]) -> str:
    providers = result["providers"]
    lines = []
    head = ["provider", "postings", "html", "reach:any", *HIDDEN_CLASSES, *UNICODE_CLASSES,
            "spans", "spans_hidden", "unmet", "dlv_spans", "dlv_hidden"]
    lines.append("\t".join(head))
    for provider, m in providers.items():
        cells = [
            provider, m.get("postings", 0), m.get("with_html", 0), m.get("reach:any", 0),
            *(f"{m.get(f'raw:{c}', 0)}/{m.get(f'reach:{c}', 0)}" for c in HIDDEN_CLASSES),
            *(m.get(f"body:{c}", 0) for c in UNICODE_CLASSES),
            m.get("spans", 0), m.get("spans_hidden", 0), m.get("spans_hidden_unmet", 0),
            m.get("delivered_spans", 0), m.get("delivered_spans_hidden", 0),
        ]
        lines.append("\t".join(str(c) for c in cells))
    lines.append("a class cell is raw/reach: postings with it in the markup / in the body")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", type=Path, default=None)
    # `os.process_cpu_count` is 3.13+; the package supports 3.11.
    cpus: int | None = getattr(os, "process_cpu_count", os.cpu_count)()
    parser.add_argument("--workers", type=int, default=max(1, (cpus or 2) - 2))
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--seed", type=int, default=387)
    parser.add_argument("--sample", type=int, default=40)
    parser.add_argument("--json", type=Path, default=None, help="Write the full result here.")
    args = parser.parse_args(argv)
    now = datetime.now().time()
    (h0, m0), (h1, m1) = NIGHTLY_WINDOW
    if (h0, m0) <= (now.hour, now.minute) < (h1, m1):
        print("refusing: 02:00-05:30 is the nightly's window", file=sys.stderr)
        return 2
    data_dir = args.data_dir or load_settings().data_dir
    result = run(data_dir, workers=args.workers, batch=args.batch, seed=args.seed,
                 sample=args.sample)
    if args.json is not None:
        args.json.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    print(_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
