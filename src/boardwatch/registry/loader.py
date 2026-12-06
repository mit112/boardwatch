"""Bundled-catalog loader (§3.2). Distinct from DB watches — health lives in
the DB / workflow, never in this YAML."""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from boardwatch.core.yamlio import load_bundled
from boardwatch.registry.validate import CatalogError, CompanyEntry, validate_entries

_BUNDLED = Path(__file__).resolve().parent / "companies.yaml"
_BOARD_CATALOG = Path(__file__).resolve().parent / "catalog.json.gz"


def load_catalog_raw(path: Path | None = None) -> list[CompanyEntry]:
    """Parse + schema-validate every entry, WITHOUT the cross-entry duplicate check."""
    if path is None:
        raw = load_bundled(_BUNDLED.read_text(encoding="utf-8")) or {}
    else:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = raw.get("companies") or []
    entries: list[CompanyEntry] = []
    for i, row in enumerate(rows):
        try:
            entries.append(CompanyEntry.model_validate(row))
        except ValidationError as exc:
            ident = (row or {}).get("slug", f"index {i}") if isinstance(row, dict) else f"index {i}"
            msg = exc.errors()[0]["msg"]
            raise CatalogError(f"invalid registry entry {ident!r}: {msg}") from exc
    return entries


def load_catalog(path: Path | None = None) -> list[CompanyEntry]:
    """Parse, schema-validate, AND reject duplicate (provider, slug) pairs."""
    return validate_entries(load_catalog_raw(path))


def starter_entries(entries: list[CompanyEntry]) -> list[CompanyEntry]:
    return [e for e in entries if "starter" in e.tags]


def load_board_catalog(path: Path | None = None) -> dict[str, Any]:
    """The probed board catalog (T392), apart from the curated `companies.yaml`: `generated_at`,
    `source`, `source_sha256`, and `boards`, each with `name`, `provider`, `slug`, `postings` and
    `checked`. Built by `tools/registry_catalog.py`; never a starter entry. Read on demand only:
    it is large, and only a search needs it."""
    data: dict[str, Any] = json.loads(gzip.decompress((path or _BOARD_CATALOG).read_bytes()))
    return data


@dataclass(frozen=True)
class RegistryHit:
    """One search result. `curated` is a `companies.yaml` entry; otherwise it is a catalog board,
    with the open postings it listed when probed and the probe date."""

    name: str
    provider: str
    slug: str
    curated: bool
    starter: bool = False
    postings: int | None = None
    checked: str | None = None


@cache
def _catalog_boards() -> dict[tuple[str, str], dict[str, Any]]:
    """The catalog's boards by provider and case-folded slug (the catalog providers ignore
    a slug's case), read once per process and only when asked."""
    return {(b["provider"], b["slug"].casefold()): b for b in load_board_catalog()["boards"]}


#: The providers the probed catalog holds (`tools/registry_catalog.py`).
CATALOG_PROVIDERS = frozenset({
    "greenhouse", "workable", "ashby", "lever", "smartrecruiters", "jibe", "eightfold",
})


def catalog_board(provider: str, slug: str) -> dict[str, Any] | None:
    """The catalog's entry for one board, or None. Reads the catalog only for a provider it
    holds. A missing or damaged catalog is None, not an error: the name is a convenience, and
    the caller falls back to the slug's reading."""
    if provider not in CATALOG_PROVIDERS:
        return None
    try:
        return _catalog_boards().get((provider, slug.casefold()))
    except (OSError, ValueError):  # gzip.BadGzipFile is an OSError, JSONDecodeError a ValueError
        return None


def search_registry(
    query: str, curated_entries: list[CompanyEntry] | None = None
) -> list[RegistryHit]:
    """Case-insensitive substring search over the name and slug: the curated entries first, then
    the catalog's boards (T393). A board in both is the curated entry, once. `curated_entries`
    is the curated list a caller already loaded; default, the bundled one."""
    q = query.casefold()
    entries = load_catalog() if curated_entries is None else curated_entries
    curated = [
        RegistryHit(e.name, e.provider, e.slug, curated=True, starter="starter" in e.tags)
        for e in entries
        if q in e.name.casefold() or q in e.slug.casefold()
    ]
    seen = {(str(e.provider), e.slug.casefold()) for e in entries}
    catalog = [
        RegistryHit(b["name"], b["provider"], b["slug"], curated=False,
                    postings=b["postings"], checked=b["checked"])
        for key, b in _catalog_boards().items()
        if key not in seen and (q in b["name"].casefold() or q in b["slug"].casefold())
    ]
    catalog.sort(key=lambda h: (-(h.postings or 0), h.name.casefold()))
    return curated + catalog
