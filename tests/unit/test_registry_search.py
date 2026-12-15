"""T393: `init` and `companies search` search the curated registry, then the probed catalog.

The catalog here is a synthetic file written per test; the curated entries are the shipped
`companies.yaml`, read for what it holds. Each test that defends a rule names the mutation it was
watched failing against.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.registry import loader
from boardwatch.registry.loader import load_board_catalog, load_catalog, search_registry
from boardwatch.store import tables
from boardwatch.store.db import get_engine

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()

#: sha256 of the starter set's sorted `provider:slug:name` lines, read off `companies.yaml` on
#: 2026-12-04. The catalog must never change it.
STARTER_FINGERPRINT = "b4a916be00469b89b9305c8b9bd0c84bb05f1aea658ff3f86d69d80f203d899c"


def _a_curated() -> tuple[str, str, str]:
    entry = load_catalog()[0]
    return str(entry.provider), entry.slug, entry.name


@pytest.fixture()
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    provider, slug, _name = _a_curated()
    boards = [
        {"name": "Zorblax Robotics", "provider": "greenhouse", "slug": "zorblax", "postings": 12,
         "checked": "2026-12-04"},
        {"name": "Zorblax Labs", "provider": "ashby", "slug": "zorblaxlabs", "postings": 40,
         "checked": "2026-12-04"},
        # A board the curated file also holds, under another name: the curated entry must win.
        {"name": "Impostor Name", "provider": provider, "slug": slug, "postings": 3,
         "checked": "2026-12-04"},
        # ... and again in another case: the five providers ignore a slug's case.
        {"name": "Impostor Name", "provider": provider, "slug": slug.upper(), "postings": 3,
         "checked": "2026-12-04"},
    ]
    path = tmp_path / "catalog.json.gz"
    path.write_bytes(gzip.compress(json.dumps({
        "generated_at": "2026-12-04", "source": "test", "source_sha256": "x", "boards": boards,
    }).encode()))
    monkeypatch.setattr(loader, "_BOARD_CATALOG", path)
    loader._catalog_boards.cache_clear()
    yield path
    loader._catalog_boards.cache_clear()


def test_a_catalog_board_is_found_after_the_curated_ones(catalog: Path) -> None:
    del catalog
    hits = search_registry("zorblax")
    # Most postings first among catalog boards.
    assert [(h.provider, h.slug, h.curated) for h in hits] == [
        ("ashby", "zorblaxlabs", False), ("greenhouse", "zorblax", False),
    ]
    assert hits[0].postings == 40 and hits[0].checked == "2026-12-04"


def test_a_board_in_both_is_the_curated_entry_once(catalog: Path) -> None:
    """Mutation watched failing: catalog hits not filtered by the curated keys (the board
    appears twice, once as "Impostor Name")."""
    del catalog
    provider, slug, name = _a_curated()
    hits = [h for h in search_registry(slug)
            if (h.provider, h.slug.casefold()) == (provider, slug.casefold())]
    assert [(h.name, h.curated) for h in hits] == [(name, True)]
    assert not search_registry("impostor")


def test_the_starter_set_is_unchanged() -> None:
    lines = sorted(
        f"{e.provider}:{e.slug}:{e.name}" for e in load_catalog() if "starter" in e.tags
    )
    assert hashlib.sha256("\n".join(lines).encode()).hexdigest() == STARTER_FINGERPRINT


def test_the_catalog_is_read_only_on_a_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lazy load: with the catalog file gone, everything but a search still works.
    Mutation watched failing: reading the catalog at import or in `load_catalog`."""
    monkeypatch.setattr(loader, "_BOARD_CATALOG", tmp_path / "absent.json.gz")
    loader._catalog_boards.cache_clear()
    try:
        assert load_catalog()
        assert loader.starter_entries(load_catalog())
        with pytest.raises(FileNotFoundError):
            search_registry("anything")
    finally:
        loader._catalog_boards.cache_clear()


def test_companies_search_shows_provider_slug_postings_and_date(
    catalog: Path, tmp_path: Path
) -> None:
    del catalog
    result = runner.invoke(app, ["--data-dir", str(tmp_path / "data"), "companies", "search",
                                 "zorblax"])
    assert result.exit_code == 0, result.output
    for text in ("Zorblax Labs", "ashby", "zorblaxlabs", "40", "2026-12-04", "--verify"):
        assert text in result.output, text


def test_adding_a_catalog_board_stores_the_catalog_name_as_a_user_board(
    catalog: Path, tmp_path: Path
) -> None:
    """Mutation watched failing: `companies add` naming a catalog board after its slug."""
    del catalog
    data = tmp_path / "data"
    result = runner.invoke(app, ["--data-dir", str(data), "companies", "add", "ashby:zorblaxlabs"])
    assert result.exit_code == 0, result.output
    with get_engine(data).connect() as conn:
        row = conn.execute(select(tables.companies.c.name, tables.companies.c.source).where(
            tables.companies.c.slug == "zorblaxlabs")).one()
    assert (row.name, row.source) == ("Zorblax Labs", "user")


def test_a_catalog_board_added_in_another_case_still_gets_its_catalog_name(
    catalog: Path, tmp_path: Path
) -> None:
    """Mutation watched failing: the catalog looked up by the exact slug (named after the slug)."""
    del catalog
    data = tmp_path / "data"
    result = runner.invoke(app, ["--data-dir", str(data), "companies", "add", "ashby:ZorblaxLabs"])
    assert result.exit_code == 0, result.output
    with get_engine(data).connect() as conn:
        names = conn.execute(select(tables.companies.c.name)).scalars().all()
    assert names == ["Zorblax Labs"]


def test_the_readme_count_comes_from_the_shipped_files() -> None:
    """"About N boards" is the curated entries plus the catalog's, to the nearest hundred."""
    total = len(load_catalog()) + len(load_board_catalog()["boards"])
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"search of about ([\d,]+) boards", readme)
    assert match is not None
    assert match.group(1) == f"{round(total, -2):,}"


@pytest.mark.parametrize(("provider", "slug"), [
    ("jibe", "jobs.northwind.test"), ("eightfold", "northwind.eightfold.ai"),
])
def test_host_catalog_lookup_for_companies_add(
    catalog: Path, provider: str, slug: str
) -> None:
    payload = load_board_catalog(catalog)
    board = {"name": "Northwind Tools", "provider": provider, "slug": slug,
             "postings": 2, "checked": "2026-12-05"}
    payload["boards"].append(board)
    catalog.write_bytes(gzip.compress(json.dumps(payload).encode()))
    assert loader.catalog_board(provider, slug.upper()) == board


def test_a_curated_slug_in_another_case_still_hides_its_catalog_twin(
    catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A curated entry spelled `Stripe` and a catalog board `stripe` are one board.
    Mutation watched failing: the curated keys compared by the exact slug (two hits)."""
    del catalog
    provider, slug, name = _a_curated()
    entries = load_catalog()
    respelled = [e.model_copy(update={"slug": e.slug.title()}) if e.slug == slug else e
                 for e in entries]
    monkeypatch.setattr(loader, "load_catalog", lambda path=None: respelled)
    hits = [h for h in search_registry(slug) if h.provider == provider
            and h.slug.casefold() == slug.casefold()]
    assert [(h.name, h.curated) for h in hits] == [(name, True)]


def test_companies_add_reads_no_catalog_for_a_board_it_cannot_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog holds five providers; any other add must not read it, and a damaged catalog
    must not break an add. Mutations watched failing: no provider check (the TikTok add reads
    the catalog); no fallback on a corrupt file (the Ashby add tracebacks)."""
    reads: list[bool] = []
    real = loader._catalog_boards
    monkeypatch.setattr(loader, "_catalog_boards", lambda: reads.append(True) or real())
    data = tmp_path / "data"
    try:
        result = runner.invoke(app, ["--data-dir", str(data), "companies", "add",
                                     "tiktok:tiktok"])
        assert result.exit_code == 0, result.output
        assert reads == []
        monkeypatch.setattr(loader, "_catalog_boards", real)
        real.cache_clear()
        corrupt = tmp_path / "corrupt.json.gz"
        corrupt.write_bytes(b"not gzip")
        monkeypatch.setattr(loader, "_BOARD_CATALOG", corrupt)
        result = runner.invoke(app, ["--data-dir", str(data), "companies", "add", "ashby:acme"])
        assert result.exit_code == 0, result.output
    finally:
        loader._catalog_boards.cache_clear()


def _watch_rows(data: Path) -> list[tuple[str, str, str, str]]:
    with get_engine(data).connect() as conn:
        rows = conn.execute(
            select(
                tables.companies.c.provider,
                tables.companies.c.slug,
                tables.companies.c.name,
                tables.companies.c.source,
            )
        ).all()
    return [tuple(r) for r in rows]


def _init_profile() -> str:
    return "Backend engineer: Python, Go.\nBackend Engineer\n\n\nn\nn\nsoftware\n"


def test_init_paste_names_a_catalog_board_from_the_catalog(
    catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board pasted into `init` choice 3 that the catalog holds is named by the catalog and,
    like `companies add`, stays a `user` board: lower-case URL, mixed-case URL, the qualified
    form and a bare greenhouse slug. The mixed-case paste resolves onto the lower-case row
    (`upsert_watch` case-folds the slug against the store), so three pastes of one board are
    one row.

    Mutation watched failing: no catalog lookup on the paste path (name falls to the slug; the
    exact mixed-case spellings miss a case-sensitive lookup).
    """
    del catalog
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    paste = (
        "https://jobs.ashbyhq.com/zorblaxlabs, "
        "https://jobs.ashbyhq.com/ZorblaxLabs, "
        "ashby:zorblaxlabs, zorblax"
    )
    data = tmp_path / "data"
    result = runner.invoke(
        app, ["--data-dir", str(data), "init"], input="3\n" + paste + "\n" + _init_profile()
    )
    assert result.exit_code == 0, result.output
    rows = _watch_rows(data)
    assert rows == [
        ("ashby", "zorblaxlabs", "Zorblax Labs", "user"),
        ("greenhouse", "zorblax", "Zorblax Robotics", "user"),
    ]


def test_init_paste_keeps_the_slug_name_for_a_board_outside_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Controls: a board in neither registry nor catalog keeps the slug name (today's paste
    behaviour), and a curated entry keeps precedence over its catalog impostor (the curated
    file's name, `registry` source). A control: green on base. Also the starter path (choice 1)
    is unchanged by the paste-path lookup — same names, same sources.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    provider, slug, name = _a_curated()
    data = tmp_path / "data"
    paste = f"ashby:neverheardof, {provider}:{slug}"
    result = runner.invoke(
        app, ["--data-dir", str(data), "init"], input="3\n" + paste + "\n" + _init_profile()
    )
    assert result.exit_code == 0, result.output
    rows = sorted(_watch_rows(data))
    assert rows == sorted(
        [
            ("ashby", "neverheardof", "neverheardof", "user"),
            (provider, slug, name, "registry"),
        ]
    )

    starter_data = tmp_path / "starter-data"
    result = runner.invoke(
        app, ["--data-dir", str(starter_data), "init"], input="1\n" + _init_profile()
    )
    assert result.exit_code == 0, result.output
    starter = sorted(_watch_rows(starter_data))
    assert starter == sorted(
        (str(e.provider), e.slug, e.name, "registry") for e in load_catalog() if "starter" in e.tags
    )


def test_init_paste_survives_a_damaged_catalog_and_names_by_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A corrupt bundled catalog is None to `catalog_board`, so the paste path falls back to the
    slug name instead of aborting init — the same fallback `companies add` gets. Mutation
    watched failing: the catalog read unguarded, or refreshing a cached board table.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    corrupt = tmp_path / "corrupt.json.gz"
    corrupt.write_bytes(b"not gzip")
    monkeypatch.setattr(loader, "_BOARD_CATALOG", corrupt)
    loader._catalog_boards.cache_clear()
    try:
        data = tmp_path / "data"
        result = runner.invoke(
            app, ["--data-dir", str(data), "init"], input="3\nashby:zorblaxlabs\n" + _init_profile()
        )
        assert result.exit_code == 0, result.output
    finally:
        loader._catalog_boards.cache_clear()
    assert _watch_rows(data) == [("ashby", "zorblaxlabs", "zorblaxlabs", "user")]


def test_init_probes_a_picked_catalog_board_and_names_it_from_the_catalog(
    catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A catalog board was live when checked, not now. Mutations watched failing: the probe
    result ignored (the dead board is watched); the slug as the name."""
    del catalog
    from boardwatch.cli import init_cmd
    from boardwatch.providers.base import BoardHealth

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    probed: list[list[tuple[str, str]]] = []

    def probe(targets: list[tuple[str, str]], _settings: object) -> dict[tuple[str, str], Any]:
        probed.append(list(targets))
        return {t: BoardHealth.DEAD if t[1] == "zorblax" else BoardHealth.OK for t in targets}

    monkeypatch.setattr(init_cmd, "_probe", probe)
    data = tmp_path / "data"
    profile = "Backend engineer: Python, Go.\nBackend Engineer\n\n\nn\nn\nsoftware\n"
    result = runner.invoke(app, ["--data-dir", str(data), "init"],
                           input="2\nzorblax\ny\ny\n" + profile)

    assert result.exit_code == 0, result.output
    assert probed == [[("ashby", "zorblaxlabs"), ("greenhouse", "zorblax")]]
    assert "not adding greenhouse:zorblax" in result.output
    with get_engine(data).connect() as conn:
        rows = conn.execute(select(tables.companies.c.provider, tables.companies.c.slug,
                                   tables.companies.c.name, tables.companies.c.source)).all()
    assert [tuple(r) for r in rows] == [("ashby", "zorblaxlabs", "Zorblax Labs", "user")]
