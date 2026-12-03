"""`gaps_payload` (T383, D-732): the requirement terms a user's delivered leads ask for, bucketed
against the MASTER résumé as `have` / `mentioned` / `gap`.

Every expected number below is counted by hand from the fixture bodies and the bundled taxonomy's
canonical names (Python, Rust, Kubernetes, React, Terraform), never by re-running the payload.
Each test that defends a rule names the mutation it was watched failing against.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, insert

from boardwatch.core.settings import load_settings
from boardwatch.delivery import api
from boardwatch.delivery.api import (
    _TERM_CACHE,
    ApiContext,
    gaps_panel_payload,
    gaps_payload,
    rising_terms,
)
from boardwatch.store.applications import create_application
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import artifacts, board_scans, companies, jobs, posting_versions, runs
from tests.conftest import write_bundled_role_taxonomy

NOW = datetime(2026, 8, 26, 12, 0, 0)

# The master résumé. Python is a skill FACT (a `skill_groups` item); Rust appears only in the
# education line, which coverage deliberately excludes; Terraform appears in both, so it is `have`.
# Kubernetes and React appear nowhere.
RESUME = """\
header:
  - "Test Owner"
  - "owner@example.com"
education:
  - "BSc Computer Science — Example University — thesis written in Rust and Terraform"
skill_groups:
  - label: "Languages"
    items: ["Python", "Terraform"]
entries:
  - entry_id: "one"
    heading: "Engineer — Example Co — 2021"
    bullets:
      - bullet_id: "one-1"
        text: "Shipped internal tooling used by the whole team"
"""

THIN = "We value kindness and curiosity in everyone we hire."


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    write_bundled_role_taxonomy(tmp_path / "config")


@pytest.fixture(autouse=True)
def _clean_memo() -> Iterator[None]:
    _TERM_CACHE.clear()
    yield
    _TERM_CACHE.clear()


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    settings = load_settings()
    (settings.config_dir / "resume.yaml").write_text(RESUME, encoding="utf-8")
    return ApiContext(
        settings=settings,
        out_root=tmp_path,
        queue_root=tmp_path,
        owner_name="Test Owner",
        platform="darwin",
    )


def _deliver(
    conn: Connection,
    key: str,
    body: str,
    *,
    job_id: int | None = None,
    status: str = "open",
    delivered_at: datetime = NOW,
    tex_uri: str | None = None,
) -> tuple[int, int]:
    """One delivered lead on an enumerated board. Returns `(posting_id, job_id)`; pass `job_id`
    to make a sibling posting of an existing canonical job."""
    company_id = int(conn.execute(insert(companies).values(
        name=f"Acme {key}", provider="greenhouse", slug=f"acme-{key}", source="user", watched=True,
    )).inserted_primary_key[0])
    run_id = int(conn.execute(
        insert(runs).values(started_at=NOW, boards_attempted=0)
    ).inserted_primary_key[0])
    conn.execute(insert(board_scans).values(
        run_id=run_id, company_id=company_id, started_at=NOW, finished_at=NOW,
        status="complete", postings_listed=1,
    ))
    job = job_id if job_id is not None else int(
        conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0]
    )
    posting_id = int(insert_posting(
        conn, company_id=company_id, job_id=job, provider_posting_id=key,
        title="Software Engineer", normalized_title="software engineer",
        url=f"https://boards.test/{key}", locations_json=["Boston, MA"], remote_policy="remote",
        posted_at=NOW - timedelta(days=2), first_seen_at=NOW, last_seen_at=NOW, status=status,
        closed_at=NOW if status == "closed" else None, consecutive_missing=0,
        content_hash=f"hash-{key}", body_text=body,
    ))
    version_id = int(conn.execute(insert(posting_versions).values(
        posting_id=posting_id, content_hash=f"v-{key}", body_text=body, captured_at=NOW,
        capture_reason="new",
    )).inserted_primary_key[0])
    conn.execute(insert(artifacts).values(
        posting_version_id=version_id, kind="resume_tailored",
        uri=tex_uri or f"/out/{key}/tailored-{posting_id}.tex", generator="boardwatch.tailor",
        media_type="text/x-tex", meta_json={"pdf_uri": None}, created_at=delivered_at,
        run_id=None,
    ))
    return posting_id, job


def _gaps(engine: Engine, ctx: ApiContext, **kwargs: Any) -> dict[str, Any]:
    with engine.connect() as conn:
        return gaps_payload(conn, ctx, days=kwargs.pop("days", 30), now=NOW, **kwargs)


def _terms(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["term"]: entry for entry in payload["terms"]}


# ------------------------------------------------------------------------------- the denominator


def test_the_share_is_over_leads_that_named_a_term_and_excludes_ineligible(
    engine: Engine, ctx: ApiContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three measured leads; Kubernetes is in two, so 2 of 3. The fourth lead is thin and the
    fifth is ruled ineligible, and it asks for Kubernetes too.

    Mutation watched failing: the denominator as every delivered lead (ineligible and thin
    included) reads Kubernetes 3/5; counting the ineligible lead reads leads=3.
    """
    with engine.begin() as conn:
        _deliver(conn, "a", "We work in Python and Kubernetes.")
        _deliver(conn, "b", "We work in Rust and Kubernetes.")
        _deliver(conn, "c", "We work in React.")
        _deliver(conn, "thin", THIN)
        ruled, _ = _deliver(conn, "ruled", "We work in Kubernetes.")

    real = api.delivered_unapplied

    def with_one_ineligible(conn: Connection, **kwargs: Any) -> list[Any]:
        return [
            dataclasses.replace(row, verdict="ineligible") if row.posting_id == ruled else row
            for row in real(conn, **kwargs)
        ]

    monkeypatch.setattr(api, "delivered_unapplied", with_one_ineligible)
    payload = _gaps(engine, ctx)
    assert payload["leads"] == 4
    assert payload["measured"] == 3
    kube = _terms(payload)["Kubernetes"]
    assert (kube["leads"], kube["share"]) == (2, pytest.approx(2 / 3))
    assert kube["bucket"] == "gap"


def test_a_thin_jd_is_counted_apart_and_never_as_zero(engine: Engine, ctx: ApiContext) -> None:
    """Mutation watched failing: counting a thin lead into `measured` reads Kubernetes 1/2."""
    with engine.begin() as conn:
        _deliver(conn, "a", "We work in Kubernetes.")
        _deliver(conn, "thin", THIN)
    payload = _gaps(engine, ctx)
    assert (payload["leads"], payload["measured"], payload["no_requirements"]) == (2, 1, 1)
    assert _terms(payload)["Kubernetes"]["share"] == pytest.approx(1.0)


def test_two_postings_of_one_job_count_once(engine: Engine, ctx: ApiContext) -> None:
    """Mutation watched failing: counting postings rather than jobs reads Kubernetes leads=2."""
    with engine.begin() as conn:
        _, job = _deliver(conn, "first", "We work in Kubernetes.")
        _deliver(conn, "sibling", "We work in Kubernetes.", job_id=job)
        _deliver(conn, "other", "We work in React.")
    payload = _gaps(engine, ctx)
    assert payload["leads"] == 2
    kube = _terms(payload)["Kubernetes"]
    assert (kube["leads"], kube["share"]) == (1, pytest.approx(1 / 2))


def test_only_the_window_counts(engine: Engine, ctx: ApiContext) -> None:
    """A lead delivered 40 days ago is outside a 30-day window and inside a 60-day one."""
    with engine.begin() as conn:
        _deliver(conn, "now", "We work in React.")
        _deliver(conn, "old", "We work in Kubernetes.", delivered_at=NOW - timedelta(days=40))
    assert "Kubernetes" not in _terms(_gaps(engine, ctx, days=30))
    assert _terms(_gaps(engine, ctx, days=60))["Kubernetes"]["leads"] == 1


def test_an_applied_job_still_counts(engine: Engine, ctx: ApiContext) -> None:
    """D-732: the population is what was delivered, applied or not, so a user who applies to
    every lead still has a report. Mutation watched failing: excluding applied jobs (the queue's
    own rule) drops Kubernetes from the list."""
    with engine.begin() as conn:
        _, job = _deliver(conn, "applied", "We work in Kubernetes.")
        create_application(conn, job_id=job, status="applied", occurred_at=NOW)
    assert _terms(_gaps(engine, ctx))["Kubernetes"]["leads"] == 1


# ------------------------------------------------------------------------------------ the buckets


def test_have_mentioned_and_gap_are_separate(engine: Engine, ctx: ApiContext) -> None:
    """Python is a skill fact (`have`, counted, not listed). Rust is only in the education line
    (`mentioned`). Kubernetes is nowhere (`gap`). Terraform is in both, and a fact wins.

    Mutations watched failing: dropping the prose read turns Rust into `gap`; checking prose
    before facts turns Terraform into `mentioned`.
    """
    with engine.begin() as conn:
        _deliver(conn, "a", "We work in Python, Rust, Kubernetes and Terraform.")
    payload = _gaps(engine, ctx)
    terms = _terms(payload)
    assert set(terms) == {"Rust", "Kubernetes"}
    assert terms["Rust"]["bucket"] == "mentioned"
    assert terms["Kubernetes"]["bucket"] == "gap"
    assert payload["have_terms"] == 2  # Python and Terraform


def test_a_term_only_the_tailored_resume_carries_reads_gap(
    engine: Engine, ctx: ApiContext, tmp_path: Path
) -> None:
    """The anti-echo rule. The delivered tailored résumé names React; the master does not.

    Mutation watched failing: reading the résumé skills from the tailored output at the
    artifact's uri instead of the master reads React as `have` and drops it from the list.
    """
    tailored = tmp_path / "out" / "tailored.tex"
    tailored.parent.mkdir(parents=True)
    tailored.write_text(r"\item Built the React front end", encoding="utf-8")
    with engine.begin() as conn:
        _deliver(conn, "a", "We work in React.", tex_uri=str(tailored))
    react = _terms(_gaps(engine, ctx))["React"]
    assert react["bucket"] == "gap"


def test_a_term_carries_its_lanes_sources_and_at_most_three_examples(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        ids = [_deliver(conn, f"k{i}", "We work in Kubernetes.",
                        delivered_at=NOW - timedelta(hours=i))[0] for i in range(4)]
        qual, _ = _deliver(conn, "q", "About us.\n\nQualifications\n- Kubernetes experience\n")
    kube = _terms(_gaps(engine, ctx))["Kubernetes"]
    assert kube["leads"] == 5
    assert kube["sources"] == {"body": 4, "qualifications": 1}
    # Most recently delivered first, a tie going to the later delivery: `qual` and k0 are both
    # at NOW and `qual` was delivered second; k1 is an hour older; k2 and k3 fall off.
    assert kube["examples"] == [qual, ids[0], ids[1]]
    assert kube["lanes"]


# ---------------------------------------------------------------------------------------- lanes


def test_the_lanes_partition_the_population_and_closed_is_only_in_all(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        _deliver(conn, "open", "We work in Kubernetes.")
        _deliver(conn, "closed", "We work in Kubernetes.", status="closed")
    every = _gaps(engine, ctx, lane="all")
    apply = _gaps(engine, ctx, lane="apply")
    review = _gaps(engine, ctx, lane="review")
    assert every["leads"] == 2
    assert every["lanes"]["closed"] == 1
    assert apply["leads"] + review["leads"] == 1
    assert "closed" in _terms(every)["Kubernetes"]["lanes"]


# --------------------------------------------------------------------------------- no résumé


def test_no_master_resume_is_a_named_problem_not_an_all_gap_report(
    engine: Engine, ctx: ApiContext
) -> None:
    (ctx.settings.config_dir / "resume.yaml").unlink()
    with engine.begin() as conn:
        _deliver(conn, "a", "We work in Kubernetes.")
    payload = _gaps(engine, ctx)
    assert payload["problem"] == "no_resume"
    assert payload["terms"] == []


def test_the_pooled_parse_gives_the_serial_answer(
    engine: Engine, ctx: ApiContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past `PARALLEL_PARSE_MIN` bodies the parse runs in a process pool; its answer, lead by
    lead, must be the in-process one. Mutation watched failing: the pool's results zipped back
    onto the versions in reverse order."""
    bodies = ["We work in Kubernetes.", "We work in Rust.", "We work in React.", THIN]
    with engine.begin() as conn:
        for i, body in enumerate(bodies):
            _deliver(conn, f"p{i}", body, delivered_at=NOW - timedelta(minutes=i))
    serial = _gaps(engine, ctx)
    _TERM_CACHE.clear()
    monkeypatch.setattr(api, "PARALLEL_PARSE_MIN", 1)
    monkeypatch.setattr(api, "_parse_workers", lambda: 2)
    assert _gaps(engine, ctx) == serial
    assert {t["term"] for t in serial["terms"]} == {"Kubernetes", "Rust", "React"}


def test_each_example_carries_the_title_company_and_link_the_panel_prints(
    engine: Engine, ctx: ApiContext
) -> None:
    """T384: the panel links an example to its posting, so the payload names every example once.
    Mutation watched failing: building `postings` from the first term's examples only drops `r`."""
    with engine.begin() as conn:
        k, _ = _deliver(conn, "k", "We work in Kubernetes.")
        r, _ = _deliver(conn, "r", "We work in React.")
    postings = {p["posting_id"]: p for p in _gaps(engine, ctx)["postings"]}
    assert set(postings) == {k, r}
    assert postings[k] == {
        "posting_id": k, "title": "Software Engineer", "company": "Acme k",
        "url": "https://boards.test/k",
    }


# ------------------------------------------------------------- the panel: what rose (T384)


def _fill(conn: Connection, prefix: str, *, asks: int, of: int, at: datetime) -> None:
    """`of` measured leads delivered just before `at`; the first `asks` ask for Kubernetes and
    the rest for React."""
    for i in range(of):
        body = "We work in Kubernetes." if i < asks else "We work in React."
        _deliver(conn, f"{prefix}{i}", body, delivered_at=at - timedelta(minutes=i))


def _panel(engine: Engine, ctx: ApiContext, days: int = 30) -> dict[str, Any]:
    with engine.connect() as conn:
        return gaps_panel_payload(conn, ctx, days=days, now=NOW)


def test_a_term_at_2_of_20_then_12_of_20_is_rising(engine: Engine, ctx: ApiContext) -> None:
    """The ticket's case, through the store. React goes 18/20 to 8/20, so it is not rising."""
    with engine.begin() as conn:
        _fill(conn, "then", asks=2, of=20, at=NOW - timedelta(days=45))
        _fill(conn, "now", asks=12, of=20, at=NOW - timedelta(hours=1))
    panel = _panel(engine, ctx)
    comparison = panel["comparison"]
    assert (panel["measured"], comparison["measured"], comparison["leads"]) == (20, 20, 20)
    assert comparison["comparable"] is True
    assert [r["term"] for r in comparison["rising"]] == ["Kubernetes"]
    kube = comparison["rising"][0]
    assert (kube["previous_leads"], kube["leads"]) == (2, 12)
    assert (kube["previous_share"], kube["share"]) == (pytest.approx(0.1), pytest.approx(0.6))
    assert kube["bucket"] == "gap"


def test_the_previous_window_ends_where_the_current_one_starts(
    engine: Engine, ctx: ApiContext
) -> None:
    """[now - 2d, now - d) against [now - d, now]. A lead delivered exactly at now - d is the
    current window's alone; one a minute earlier is the previous window's; one older than 2d is
    in neither.

    Mutations watched failing: the previous window read without its upper bound counts `edge`
    too (measured 2); a previous window of [now - 2d - d, now - d) counts `ancient` (measured 2).
    """
    with engine.begin() as conn:
        _deliver(conn, "edge", "We work in Kubernetes.", delivered_at=NOW - timedelta(days=30))
        _deliver(conn, "before", "We work in Rust.",
                 delivered_at=NOW - timedelta(days=30, minutes=1))
        _deliver(conn, "ancient", "We work in React.",
                 delivered_at=NOW - timedelta(days=60, minutes=1))
    panel = _panel(engine, ctx)
    assert set(_terms(panel)) == {"Kubernetes"}
    assert (panel["measured"], panel["comparison"]["measured"]) == (1, 1)


def _window(measured: int, asked: dict[str, int], *, leads: int | None = None) -> dict[str, Any]:
    """A `gaps_payload`-shaped window, written by hand."""
    return {
        "since": "2026-01-01T00:00:00",
        "leads": measured if leads is None else leads,
        "measured": measured,
        "terms": [
            {"term": term, "bucket": "gap", "leads": n, "share": n / measured}
            for term, n in asked.items()
        ],
    }


def _rising(previous: dict[str, Any], current: dict[str, Any]) -> list[str]:
    return [r["term"] for r in rising_terms(current, previous)["rising"]]


def test_rising_compares_shares_not_counts_at_unequal_windows() -> None:
    """Go: 2/10 (20%) then 12/100 (12%): ten more leads, eight points down, so not rising.
    Rust: 30/100 (30%) then 5/10 (50%): 25 fewer leads, 20 points up, so rising.

    Mutation watched failing: comparing counts over the current window (`100 * (a - b) >=
    10 * m1`) reads Go as rising and Rust as not."""
    assert _rising(_window(10, {"Go": 2}), _window(100, {"Go": 12})) == []
    assert _rising(_window(100, {"Rust": 30}), _window(10, {"Rust": 5})) == ["Rust"]


def test_ten_points_exactly_is_rising_and_nine_is_not() -> None:
    """"Moved by at least 10 points". 2/10 then 3/10 is exactly 10 points, which floating-point
    subtraction reads as 9.999... Mutations watched failing: `a/m1 - b/m0 >= 0.10` in floats,
    and `>` for `>=`, both drop Go."""
    assert _rising(_window(10, {"Go": 2}), _window(10, {"Go": 3})) == ["Go"]
    assert _rising(_window(100, {"Go": 20}), _window(100, {"Go": 29})) == []


def test_a_term_no_previous_lead_asked_for_rises_from_zero() -> None:
    """Mutation watched failing: skipping terms absent from the previous window drops Rust."""
    assert _rising(_window(10, {"Go": 1}), _window(10, {"Go": 1, "Rust": 2})) == ["Rust"]


def test_each_window_needs_ten_leads_that_named_a_term() -> None:
    """The share's denominator is `measured`, so the minimum is on it, not on `leads`.

    Mutations watched failing: `>` for `>=` makes 10 and 10 not comparable; reading `leads`
    makes a window of 15 leads with 9 measured comparable."""
    ten = rising_terms(_window(10, {"Go": 5}), _window(10, {"Go": 1}))
    assert (ten["comparable"], [r["term"] for r in ten["rising"]]) == (True, ["Go"])
    thin = rising_terms(_window(10, {"Go": 5}), _window(9, {"Go": 1}, leads=15))
    assert (thin["comparable"], thin["rising"], thin["measured"], thin["leads"]) == (
        False, [], 9, 15,
    )
