"""T392: the board catalog built from open-jobs' CC0 `slugs.json`.

Every input is synthetic: a 20-entry `slugs.json` written here, and providers that answer from
memory. Expected values come from the ticket (five providers, a board with no stated name is left
out, a curated board never appears) and from the fixtures. Each test that defends a rule names the
mutation it was watched failing against.
"""

from __future__ import annotations

import dataclasses
import gzip
import hashlib
import json
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting
from boardwatch.core.politeness import FetchFailure, FetchResult
from boardwatch.lanes.common_crawl import stated_employer_name
from boardwatch.providers.jibe import parse_job as parse_jibe_job
from boardwatch.registry.loader import load_board_catalog, load_catalog
from tools import registry_catalog as rc
from tools.registry_catalog import Probe

TODAY = date(2026, 12, 4)


def _daytime() -> datetime:
    return datetime(2026, 12, 4, 12)

#: The five providers, one Ashby pair that differs only in case, one SmartRecruiters pair that
#: normalizes to one slug, three from providers out of scope, and two curated boards, one of them
#: spelled in another case than the list spells it.
SLUGS: dict[str, Any] = {
    "schema": 2,
    "ats": {
        "greenhouse": ["acme", "beta", "stripe", " "],
        "workable": ["gamma", "delta"],
        "ashby": ["epsilon", "zeta", "Foo", "foo", "linear"],
        "lever": ["eta", "theta"],
        "smartrecruiters": ["Iota", "iota", "Kappa"],
        "bamboohr": ["x", "y"],
        "workday": ["z"],
    },
}
CURATED = {("greenhouse", "stripe"), ("ashby", "Linear")}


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
        # Ashby ignores a slug's case: `Foo` and `foo` are one board, `linear` is curated `Linear`.
        # Mutation watched failing: dedup and the curated check on the exact slug.
        "ashby": ["epsilon", "zeta", "Foo"],
        "lever": ["eta", "theta"],
        "smartrecruiters": ["iota", "kappa"],  # lowercased by its own normalizer, then deduped
        "jibe": [],
        "eightfold": [],
    }


def test_host_entries_have_one_canonical_board_or_are_excluded() -> None:
    # Sanitized shapes from the pinned source: Jibe hosts, Eightfold tenant labels, and
    # host-only providers whose input cannot identify a site or locale.
    raw = json.dumps({"ats": {
        "jibe": ["Careers.Acme.test", "careers.acme.test.", "jobs.example.test/path"],
        "eightfold": ["Northwind", "northwind", "held", "shared.site"],
        "workday": ["acme.wd1.myworkdayjobs.com"],
        "oraclecloud": ["acme.fa.us1.oraclecloud.com"],
        "phenom": ["jobs.acme.test"],
    }}).encode()
    queues = rc.load_source(
        raw, {("eightfold", "held.eightfold.ai")}, sha256=hashlib.sha256(raw).hexdigest()
    )
    assert {provider: slugs for provider, slugs in queues.items() if slugs} == {
        "jibe": ["careers.acme.test"], "eightfold": ["northwind.eightfold.ai"],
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


class _Throttled:
    def get(self, url: str, *_args: object, **_kwargs: object) -> object:
        raise FetchFailure(f"HTTP 429 after 3 attempts for {url}", status_code=429)


def test_a_board_whose_name_lookup_failed_is_failed_not_live() -> None:
    """Workable listed the postings and then throttled the account read: that board is `failed`,
    so `--retry-failed` asks it again; `live` with no name would leave it out for good.
    Mutation watched failing: the default reader swallowing the failure (`live`, no name)."""
    provider = _Provider("workable", {"acme": _snapshot(3)})

    result = rc.probe_one(provider, _Throttled(), "acme", TODAY)  # type: ignore[arg-type]

    assert result == Probe("workable", "acme", "failed", checked="2026-12-04")


def test_jibe_uses_the_hiring_organization_and_refuses_conflicting_names() -> None:
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "jibe" / "normal.json"
    jobs = json.loads(fixture.read_bytes())["jobs"]
    slug = "careers.acme.test"
    postings = [parse_jibe_job(job["data"], slug) for job in jobs]
    named = _snapshot(0).model_copy(update={"postings": postings})
    one = _Provider("jibe", {slug: named})
    first = rc.probe_one(one, object(), slug, TODAY)  # type: ignore[arg-type]
    assert (first.outcome, first.postings, first.name) == ("live", 5, "Acme Corp")
    postings[1].raw_json["hiring_organization"] = "Another Employer"
    second = rc.probe_one(one, object(), slug, TODAY)  # type: ignore[arg-type]
    assert rc.entry_for(second) is None


@pytest.mark.parametrize(("title", "final_url", "expected"), [
    ("Careers at Northwind Tools", "https://northwindtools.eightfold.ai/careers", "Northwind Tools"),
    ("Careers at Northwind Tools", "https://jobs.northwindtools.test/", None),
    ("Careers at Another Employer", "https://northwindtools.eightfold.ai/careers", None),
])
def test_eightfold_title_must_name_the_board_that_was_requested(
    title: str, final_url: str, expected: str | None
) -> None:
    class CareersPage:
        def get(self, url: str, **_kwargs: object) -> FetchResult:
            assert url == "https://northwindtools.eightfold.ai/careers"
            return FetchResult(200, f"<title>{title}</title>".encode(), False, None, final_url)

    assert stated_employer_name(
        "eightfold", "northwindtools.eightfold.ai", [], CareersPage()  # type: ignore[arg-type]
    ) == expected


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
             today=TODAY, clock=_daytime)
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
             today=TODAY, clock=_daytime)
    assert asked == []
    rc.probe({"workable": ["a", "b"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY, retry_failed=True, clock=_daytime)
    assert asked == ["a"]


def test_a_torn_final_line_is_dropped_and_its_board_reprobed(tmp_path: Path) -> None:
    """A crash mid-write leaves a partial last record naming `theta`. Resume keeps `eta`,
    drops only the torn tail, and re-probes `theta`. Mutation watched failing: rejecting the
    checkpoint (today's behaviour) and dropping the tail without truncating the file (the
    re-probe appends onto the torn bytes and the next read rejects)."""
    asked: list[str] = []

    class _Counting(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            asked.append(request.slug)
            return super().fetch_board(fetcher, request)

    providers = {"lever": _Counting("lever", {"eta": _snapshot(1), "theta": _snapshot(2)})}
    checkpoint = tmp_path / "probes.jsonl"
    checkpoint.write_bytes(
        (json.dumps({"provider": "lever", "slug": "eta", "outcome": "live", "postings": 1,
                     "name": "Eta", "checked": "2026-12-03"}) + "\n").encode()
        + b'{"provider": "lever", "slug": "the'
    )
    assert [p.slug for p in rc.read_checkpoint(checkpoint)] == ["eta"]

    rc.probe({"lever": ["eta", "theta"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY, clock=_daytime)
    assert asked == ["theta"]
    assert [p.slug for p in rc.read_checkpoint(checkpoint)] == ["eta", "theta"]


def test_an_interior_malformed_line_still_rejects_the_checkpoint(tmp_path: Path) -> None:
    """Only the final line may be torn. Corruption in the middle is not a crash's partial
    write, and the checkpoint is rejected exactly as before. Mutation watched failing:
    dropping every malformed line, or only the first bad one, instead of the last only."""
    checkpoint = tmp_path / "probes.jsonl"
    good = json.dumps({"provider": "lever", "slug": "eta", "outcome": "live", "postings": 1,
                       "name": "Eta", "checked": "2026-12-03"})
    for body in (good + "\n" + '{"provider": "lever", "slug": "the' + "\n" + good + "\n",
                 '{"provider": "lever", "slug": "the' + "\n" + good + "\n"):
        checkpoint.write_text(body)
        with pytest.raises(json.JSONDecodeError):
            rc.read_checkpoint(checkpoint)


@pytest.mark.parametrize("line", [
    '{"provider": "workable", "slug": "named", "outcome": "live", "postings": 2, '
    '"name": "Named Co", "checked": "2026-12-04"}',
    '{"provider": "workable", "slug": "blank", "outcome": "live", "postings": 2, '
    '"name": "", "checked": "2026-12-04"}',
    '{"provider": "workable", "slug": "noname", "outcome": "live", "postings": 2, '
    '"name": null, "checked": "2026-12-04"}',
    '{"provider": "workable", "slug": "nokey", "outcome": "live", "postings": 2, '
    '"checked": "2026-12-04"}',
    '{"provider": "workable", "slug": "dead", "outcome": "dead", "postings": 0, '
    '"name": null, "checked": "2026-12-04"}',
    '{"provider": "workable", "slug": "empty", "outcome": "empty", "postings": 0, '
    '"name": null, "checked": "2026-12-04"}',
])
def test_retry_failed_reprobes_only_live_unnamed_boards(tmp_path: Path, line: str) -> None:
    """Old code recorded throttled boards `live` with no name; `--retry-failed` asks those
    again, and never a named live, dead or empty board. Mutations watched failing: the old
    `outcome == "failed"` only (`blank`/`noname`/`nokey` skipped) and retrying every
    outcome (`dead`/`empty` reprobed)."""
    slug = json.loads(line)["slug"]
    asked: list[str] = []

    class _Counting(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            asked.append(request.slug)
            return super().fetch_board(fetcher, request)

    providers = {"workable": _Counting("workable", {slug: _snapshot(2)})}
    checkpoint = tmp_path / "probes.jsonl"
    checkpoint.write_text(line + "\n")

    rc.probe({"workable": [slug]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY, retry_failed=True, clock=_daytime)

    assert asked == ([slug] if slug in {"blank", "noname", "nokey"} else [])


def test_retry_uses_the_latest_record_of_a_board(tmp_path: Path) -> None:
    """Latest-record-wins: a board first failed then live-named is done, and one first
    live-named then live-unnamed is retried. Mutations watched failing: first-record-wins,
    and retrying on any historical record rather than the latest."""
    asked: list[str] = []

    class _Counting(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            asked.append(request.slug)
            return super().fetch_board(fetcher, request)

    providers = {"workable": _Counting("workable", {"flip": _snapshot(1), "flop": _snapshot(1)})}
    checkpoint = tmp_path / "probes.jsonl"
    rows = [
        {"provider": "workable", "slug": "flip", "outcome": "failed", "postings": 0,
         "name": None, "checked": "2026-12-03"},
        {"provider": "workable", "slug": "flip", "outcome": "live", "postings": 1,
         "name": "Flip Co", "checked": "2026-12-04"},
        {"provider": "workable", "slug": "flop", "outcome": "live", "postings": 1,
         "name": "Flop Co", "checked": "2026-12-03"},
        {"provider": "workable", "slug": "flop", "outcome": "live", "postings": 1,
         "name": None, "checked": "2026-12-04"},
    ]
    checkpoint.write_text("".join(json.dumps(row) + "\n" for row in rows))

    rc.probe({"workable": ["flip", "flop"]}, providers, object(), checkpoint,  # type: ignore[arg-type]
             today=TODAY, retry_failed=True, clock=_daytime)

    assert asked == ["flop"]


class _Slow(_Provider):
    """Each board takes a moment, so a stop has boards left to skip."""

    def __init__(self, name: str, slugs: list[str], asked: list[str]) -> None:
        super().__init__(name, dict.fromkeys(slugs, _snapshot(1)))
        self.asked = asked

    def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
        self.asked.append(request.slug)
        time.sleep(0.01)
        return super().fetch_board(fetcher, request)


def test_an_interrupt_stops_every_worker_and_keeps_what_finished(tmp_path: Path) -> None:
    """Ctrl-C reaches the main thread; the workers must stop too, not run their whole queue.
    Mutation watched failing: no stop event (Lever probes all 200 boards)."""
    raised = threading.Event()

    class _Interrupted(_Provider):
        def fetch_board(self, fetcher: object, request: BoardRequest) -> BoardSnapshot:
            raised.set()
            raise KeyboardInterrupt

    asked: list[str] = []
    lever = [f"l{i}" for i in range(200)]
    providers = {"ashby": _Interrupted("ashby", {}), "lever": _Slow("lever", lever, asked)}
    checkpoint = tmp_path / "probes.jsonl"

    with pytest.raises(KeyboardInterrupt):
        rc.probe({"ashby": ["a"], "lever": lever}, providers, object(), checkpoint,  # type: ignore[arg-type]
                 today=TODAY, clock=_daytime)

    assert raised.is_set()
    assert len(asked) < 50
    # Every board a worker finished is in the checkpoint, so a rerun resumes after it.
    assert [p.slug for p in rc.read_checkpoint(checkpoint)] == asked


def test_the_probe_stops_when_the_nightly_window_opens(tmp_path: Path) -> None:
    """A catalog run stops before the next board when the protected window opens.
    Mutation watched failing: the window checked only before the first board."""
    asked: list[str] = []
    slugs = [f"s{i}" for i in range(10)]
    ticks = iter([datetime(2026, 12, 4, 1, 44)] * 3 + [datetime(2026, 12, 4, 1, 45)] * 100)

    rc.probe({"lever": slugs}, {"lever": _Slow("lever", slugs, asked)}, object(),  # type: ignore[arg-type]
             tmp_path / "probes.jsonl", today=TODAY, clock=lambda: next(ticks))

    assert asked == ["s0", "s1", "s2"]


def test_rechecking_titles_retries_transient_failures_and_refuses_old_case_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = tmp_path / "probes.jsonl"
    originals = [
        Probe("ashby", "fastmoon", "live", 3, "Fast Moon Technologies", "2026-12-04"),
        Probe("ashby", "polaris", "live", 2, "Polaris Labs", "2026-12-04"),
        Probe("ashby", "Polaris", "live", 2, "Polaris Labs", "2026-12-04"),
        Probe("ashby", "aster", "live", 4, "Aster", "2026-12-04"),
    ]
    checkpoint.write_text("".join(json.dumps(dataclasses.asdict(p)) + "\n" for p in originals))
    asked: list[str] = []

    def check(_provider: object, _fetcher: object, slug: str, _today: date) -> Probe:
        asked.append(slug)
        if slug == "fastmoon" and asked.count(slug) == 1:
            return Probe("ashby", slug, "failed")
        if slug == "polaris":
            return Probe("ashby", slug, "live", 2)
        return Probe("ashby", slug, "live", 3, "Fast Moon Technologies")

    monkeypatch.setattr(rc, "probe_one", check)
    queues = {"ashby": ["fastmoon", "Polaris", "aster"]}
    providers = {"ashby": _Provider("ashby", {})}
    for _ in range(3):
        rc.probe(
            queues, providers, object(), checkpoint, recheck_names=True,  # type: ignore[arg-type]
            today=TODAY, clock=_daytime,
        )
    assert asked == ["fastmoon", "polaris", "fastmoon"]
    catalog = rc.build_catalog(rc.read_checkpoint(checkpoint), set(), generated_at="2026-12-05")
    assert {board["slug"] for board in catalog["boards"]} == {"aster", "fastmoon"}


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
    """Mutations watched failing: the live check removed (`gamma` enters), the posting check
    removed (`delta` enters), the curated check on the exact slug (`ashby:LINEAR` enters)."""
    probes = [
        Probe("greenhouse", "stripe", "live", 9, "Stripe", "2026-12-04"),  # curated
        Probe("ashby", "LINEAR", "live", 9, "Linear", "2026-12-04"),  # curated as `Linear`
        Probe("workable", "gamma", "empty", 3, "Gamma", "2026-12-04"),  # named, not live
        Probe("workable", "delta", "live", 0, "Delta", "2026-12-04"),  # named, no posting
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
    assert a.read_bytes() == b.read_bytes()
    # No timestamp in the gzip header, and a fixed OS byte, so every Python writes the same bytes.
    # Mutation watched failing: a clock mtime (the two writes above can share a second).
    assert a.read_bytes()[4:8] == b"\0\0\0\0"
    assert a.read_bytes()[9] == 255
    assert load_board_catalog(a) == catalog
    assert json.loads(gzip.decompress(a.read_bytes()))["boards"][0]["name"] == "Epsilon"


def test_two_spellings_of_one_board_enter_once_and_lowercase() -> None:
    """Ashby, Greenhouse and Lever ignore a slug's case; the list held 122 boards twice.
    Mutation watched failing: boards keyed on the exact slug (`Foo` and `foo` both enter)."""
    probes = [
        Probe("ashby", "Foo", "live", 4, "Foo", "2026-12-04"),
        Probe("ashby", "foo", "live", 4, "Foo", "2026-12-04"),
        Probe("lever", "Bar", "live", 2, "Bar", "2026-12-04"),
        Probe("lever", "bar", "failed", 0, None, "2026-12-04"),  # the live spelling stands
    ]
    catalog = rc.build_catalog(probes, set(), generated_at="x")
    assert [(b["provider"], b["slug"]) for b in catalog["boards"]] == [
        ("lever", "Bar"), ("ashby", "foo"),
    ]
    assert rc.census(probes) == {"ashby": {"live": 1}, "lever": {"live": 1}}


def test_a_stored_page_title_name_is_checked_again_when_the_catalog_is_built() -> None:
    """The checkpoint was written under the looser guard; the catalog applies today's.
    Mutation watched failing: `entry_for` without the guard (`moment` enters)."""
    probes = [
        Probe("lever", "moment", "live", 3, "Just a moment...", "2026-12-04"),
        Probe("ashby", "goteleport", "live", 2, "Teleport", "2026-12-04"),
        Probe("greenhouse", "humanetech", "live", 2, "Center For Humane Technology", "x"),
    ]
    boards = rc.build_catalog(probes, set(), generated_at="x")["boards"]
    # Greenhouse states the name in a field, so no title guard applies to it.
    assert [b["slug"] for b in boards] == ["humanetech", "goteleport"]


def test_write_refuses_a_missing_or_empty_checkpoint_and_leaves_the_catalog(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A typo in `--checkpoint` wrote a catalog of zero boards and exited 0.
    Mutation watched failing: no refusal (exit 0 and the file overwritten)."""
    out = tmp_path / "catalog.json.gz"
    out.write_bytes(b"shipped")
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")

    for checkpoint in (tmp_path / "typo.jsonl", empty):
        assert rc.main(["write", "--checkpoint", str(checkpoint), "--out", str(out)]) == 2
        assert out.read_bytes() == b"shipped"
    assert "no probes" in capsys.readouterr().err


def test_write_replaces_the_catalog_whole(tmp_path: Path) -> None:
    checkpoint = tmp_path / "probes.jsonl"
    checkpoint.write_text(json.dumps(asdict_probe(
        Probe("ashby", "epsilon", "live", 4, "Epsilon", "2026-12-04"))) + "\n")
    out = tmp_path / "catalog.json.gz"
    out.write_bytes(b"shipped")

    assert rc.main(["write", "--checkpoint", str(checkpoint), "--out", str(out)]) == 0

    assert [b["slug"] for b in load_board_catalog(out)["boards"]] == ["epsilon"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["catalog.json.gz", "probes.jsonl"]


def asdict_probe(probe: Probe) -> dict[str, Any]:
    return dataclasses.asdict(probe)


# ------------------------------------------------------------------------- the shipped catalog


def test_the_census_counts_a_retried_board_once() -> None:
    probes = [Probe("workable", "a", "failed"), Probe("workable", "a", "live", 2, "A", "x")]
    assert rc.census(probes)["workable"] == {"live": 1}


def test_the_shipped_catalog_parses_and_holds_no_curated_board() -> None:
    catalog = load_board_catalog()
    curated = {(e.provider, e.slug.casefold()) for e in load_catalog()}
    keys = [(b["provider"], b["slug"].casefold()) for b in catalog["boards"]]
    assert len(keys) == len(set(keys))
    assert not curated & set(keys)
    assert {b["provider"] for b in catalog["boards"]} <= set(rc.PROVIDERS)
    assert all(b["name"] and b["postings"] >= 1 for b in catalog["boards"])
    assert catalog["source_sha256"] == rc.SOURCE_SHA256
