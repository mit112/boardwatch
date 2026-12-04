"""T392: the board catalog built from open-jobs' CC0 `slugs.json`.

Every input is synthetic: a 20-entry `slugs.json` written here, and providers that answer from
memory. Expected values come from the ticket (five providers, a board with no stated name is left
out, a curated board never appears) and from the fixtures. Each test that defends a rule names the
mutation it was watched failing against.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting
from boardwatch.registry.loader import load_board_catalog, load_catalog
from tools import registry_catalog as rc
from tools.registry_catalog import Probe

TODAY = date(2026, 12, 4)

#: 20 entries: four per provider of the five, two Workable duplicates under case, one
#: SmartRecruiters pair that normalizes to one slug, three from providers out of scope, and one
#: curated board.
SLUGS: dict[str, Any] = {
    "schema": 2,
    "ats": {
        "greenhouse": ["acme", "beta", "stripe", " "],
        "workable": ["gamma", "delta"],
        "ashby": ["epsilon", "zeta"],
        "lever": ["eta", "theta"],
        "smartrecruiters": ["Iota", "iota", "Kappa"],
        "bamboohr": ["x", "y"],
        "workday": ["z"],
    },
}
CURATED = {("greenhouse", "stripe")}


def _raw() -> bytes:
    return json.dumps(SLUGS).encode()


def _source() -> dict[str, list[str]]:
    raw = _raw()
    return rc.load_source(raw, CURATED, sha256=hashlib.sha256(raw).hexdigest())


# ---------------------------------------------------------------------------------- the source


def test_the_source_keeps_the_five_providers_normalized_without_curated_boards() -> None:
    assert _source() == {
        "greenhouse": ["acme", "beta"],  # the blank one and curated `stripe` left out
        "workable": ["gamma", "delta"],
        "ashby": ["epsilon", "zeta"],
        "lever": ["eta", "theta"],
        "smartrecruiters": ["iota", "kappa"],  # lowercased by its own normalizer, then deduped
    }


def test_a_source_that_is_not_the_pinned_one_is_refused() -> None:
    with pytest.raises(rc.SourceMismatchError):
        rc.load_source(_raw(), CURATED)  # the real pin, which this synthetic file does not match


# ----------------------------------------------------------------------------------- the probe


class _Provider:
    def __init__(self, name: str, boards: dict[str, BoardSnapshot | Exception]) -> None:
        self.name = name
        self.boards = boards

    def board_url(self, slug: str) -> str:
        return f"https://{self.name}.test/{slug}"

    def fetch_board(self, _fetcher: object, request: BoardRequest) -> BoardSnapshot:
        found = self.boards[request.slug]
        if isinstance(found, Exception):
            raise found
        return found


def _snapshot(n: int, *, status: str = "complete", dead: bool = False) -> BoardSnapshot:
    postings = [
        RawPosting(provider_posting_id=str(i), title="Engineer", url=f"https://x.test/{i}",
                   locations=[], body_text="", raw_json={"company_name": "Acme Inc"})
        for i in range(n)
    ]
    return BoardSnapshot(status=status, postings=postings, url="https://x.test",
                         observed_validators=None, dead=dead)


def _named(_provider: str, slug: str, _postings: object, _fetcher: object) -> str | None:
    return {"acme": "Acme Inc", "beta": None}.get(slug, f"Name of {slug}")


def test_probe_one_reads_live_empty_dead_and_failed_boards() -> None:
    provider = _Provider("greenhouse", {
        "acme": _snapshot(3),
        "empty": _snapshot(0),
        "gone": _snapshot(0, status="failed", dead=True),
        "boom": RuntimeError("socket"),
    })

    def one(slug: str) -> Probe:
        return rc.probe_one(provider, object(), slug, TODAY, name_of=_named)  # type: ignore[arg-type]

    assert one("acme") == Probe("greenhouse", "acme", "live", 3, "Acme Inc", "2026-12-04")
    assert one("empty").outcome == "empty"
    assert one("gone").outcome == "dead"
    assert one("boom").outcome == "failed"


def test_the_probe_resumes_from_its_checkpoint(tmp_path: Path) -> None:
    """Mutation watched failing: ignoring the checkpoint (every board is probed again)."""
    asked: list[str] = []

    class _Counting(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            asked.append(request.slug)
            return super().fetch_board(fetcher, request)

    providers = {"lever": _Counting("lever", {"eta": _snapshot(1), "theta": _snapshot(2)})}
    checkpoint = tmp_path / "probes.jsonl"
    checkpoint.write_text(json.dumps(
        {"provider": "lever", "slug": "eta", "outcome": "live", "postings": 1, "name": "Eta",
         "checked": "2026-12-03"}
    ) + "\n")
    rc.probe({"lever": ["eta", "theta"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY)
    assert asked == ["theta"]
    assert [p.slug for p in rc.read_checkpoint(checkpoint)] == ["eta", "theta"]


def test_a_failed_board_is_probed_again_only_when_asked(tmp_path: Path) -> None:
    """A throttled host fails boards in bursts; `retry_failed` asks them again, and only them.
    Mutation watched failing: `retry_failed` ignored (the failed board is skipped)."""
    asked: list[str] = []

    class _Counting(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            asked.append(request.slug)
            return super().fetch_board(fetcher, request)

    providers = {"workable": _Counting("workable", {"a": _snapshot(1), "b": _snapshot(2)})}
    checkpoint = tmp_path / "probes.jsonl"
    checkpoint.write_text("".join(json.dumps(
        {"provider": "workable", "slug": slug, "outcome": outcome, "postings": 0, "name": None,
         "checked": "2026-12-04"}) + "\n" for slug, outcome in (("a", "failed"), ("b", "empty"))))
    rc.probe({"workable": ["a", "b"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY)
    assert asked == []
    rc.probe({"workable": ["a", "b"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY, retry_failed=True)
    assert asked == ["a"]


# ---------------------------------------------------------------------------------- the catalog


def test_a_board_without_a_stated_name_is_left_out_never_named_after_its_slug() -> None:
    """Mutation watched failing: `"name": result.name or result.slug` (slug as name)."""
    probes = [
        Probe("greenhouse", "acme", "live", 3, "Acme Inc", "2026-12-04"),
        Probe("greenhouse", "beta", "live", 5, None, "2026-12-04"),
        Probe("lever", "eta", "live", 2, None, "2026-12-04"),
    ]
    catalog = rc.build_catalog(probes, CURATED, generated_at="2026-12-04")
    assert [(b["provider"], b["slug"], b["name"]) for b in catalog["boards"]] == [
        ("greenhouse", "acme", "Acme Inc"),
    ]


def test_only_live_boards_with_a_posting_and_never_a_curated_one_enter() -> None:
    probes = [
        Probe("greenhouse", "stripe", "live", 9, "Stripe", "2026-12-04"),  # curated
        Probe("workable", "gamma", "empty", 0, None, "2026-12-04"),
        Probe("workable", "delta", "dead", 0, None, "2026-12-04"),
        Probe("ashby", "zeta", "failed", 0, None, "2026-12-04"),
        Probe("ashby", "epsilon", "live", 4, "Epsilon", "2026-12-04"),
    ]
    catalog = rc.build_catalog(probes, CURATED, generated_at="2026-12-04")
    assert catalog["boards"] == [{
        "name": "Epsilon", "provider": "ashby", "slug": "epsilon", "postings": 4,
        "checked": "2026-12-04",
    }]
    assert catalog["source_sha256"] == rc.SOURCE_SHA256
    assert "starter" not in json.dumps(catalog)


def test_the_latest_probe_of_a_board_wins() -> None:
    probes = [
        Probe("lever", "eta", "live", 2, "Eta", "2026-12-03"),
        Probe("lever", "eta", "dead", 0, None, "2026-12-04"),
    ]
    assert rc.build_catalog(probes, set(), generated_at="x")["boards"] == []


def test_the_written_file_is_stable_and_loads(tmp_path: Path) -> None:
    catalog = rc.build_catalog(
        [Probe("ashby", "epsilon", "live", 4, "Epsilon", "2026-12-04")], set(),
        generated_at="2026-12-04",
    )
    a, b = tmp_path / "a.json.gz", tmp_path / "b.json.gz"
    rc.write_catalog(a, catalog)
    rc.write_catalog(b, catalog)
    assert a.read_bytes() == b.read_bytes()  # no timestamp in the gzip header
    assert load_board_catalog(a) == catalog
    assert json.loads(gzip.decompress(a.read_bytes()))["boards"][0]["name"] == "Epsilon"


# ------------------------------------------------------------------------- the shipped catalog


def test_the_census_counts_a_retried_board_once() -> None:
    probes = [Probe("workable", "a", "failed"), Probe("workable", "a", "live", 2, "A", "x")]
    assert rc.census(probes)["workable"] == {"live": 1}


def test_the_shipped_catalog_parses_and_holds_no_curated_board() -> None:
    catalog = load_board_catalog()
    curated = {(e.provider, e.slug) for e in load_catalog()}
    keys = [(b["provider"], b["slug"]) for b in catalog["boards"]]
    assert len(keys) == len(set(keys))
    assert not curated & set(keys)
    assert {b["provider"] for b in catalog["boards"]} <= set(rc.PROVIDERS)
    assert all(b["name"] and b["postings"] >= 1 for b in catalog["boards"])
    assert catalog["source_sha256"] == rc.SOURCE_SHA256
