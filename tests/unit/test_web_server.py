"""The loopback review server, driven over a real socket on 127.0.0.1.

**Every test here goes over TCP, through `http.client`, and never calls a handler method.** Half of
what this module is responsible for IS the envelope — the status code, the `WWW-Authenticate`-less
401, the CSP header, the `Content-Disposition` — and none of that exists when a handler method is
called directly. `http.client` rather than `urllib` for one specific reason: it lets a test set the
`Host` header itself, which is the only way to exercise the DNS-rebinding defence.

**The store is a fresh one on `tmp_path` for every test.** `BOARDWATCH_DATA_DIR` and
`BOARDWATCH_CONFIG_DIR` are both redirected, because the payload path resolves the eligibility
identity and the taxonomy through `load_settings()`; without the config redirect, a developer's own
`rules.yaml` override would decide the verdict assertions. The live store is never opened.

**Every refusal test carries the request that should SUCCEED.** A server that answered 401 to
everything would pass "no token is 401", "a wrong token is 401" and "a query-string token is 401"
simultaneously, and a `403` on every request would pass the Host test — so each of those asserts
the paired 200 in the same test rather than in a neighbour that could be deleted on its own. The
same rule applies to the traversal test, which asserts both that the outside-the-root path is
refused AND that a path inside the root serves those exact bytes.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, event, func, insert, select, text, update
from sqlalchemy.exc import OperationalError

from boardwatch.core.clock import utcnow
from boardwatch.core.host_class import classify_host
from boardwatch.core.settings import load_settings
from boardwatch.delivery import DRAIN_DIRS
from boardwatch.delivery import queue as queue_mod
from boardwatch.delivery import server as server_mod
from boardwatch.delivery.answers import (
    WORK_AUTH_JURISDICTION_WORDS,
    WORK_AUTH_STATUS_WORDS,
)
from boardwatch.delivery.api import GAPS_MAX_DAYS, TRENDS_LIMIT, ApiContext, local_today
from boardwatch.delivery.queue import MANUAL_DIR, SKIPPED_DIR, sync_queue
from boardwatch.delivery.server import (
    CONTENT_SECURITY_POLICY,
    FOLLOWUP_DATE_REASON,
    FOLLOWUP_RANGE_REASON,
    TOKEN_FILENAME,
    WRITE_BUSY_TIMEOUT_MS,
    BundleMissingError,
    NonLoopbackBindError,
    ReviewServer,
    build_server,
    load_or_create_token,
    static_root,
)
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import evaluate, write_evaluation
from boardwatch.eligibility.facts import Facts, Policy, WorkAuthFact, facts_payload
from boardwatch.eligibility.final_gate import record_gate_verdict
from boardwatch.eligibility.hashing import build_identity
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.eligibility.resolve import declared_fields
from boardwatch.store import company_hiring_queries as chq
from boardwatch.store import db as store_db
from boardwatch.store.applications import create_application
from boardwatch.store.db import DB_FILENAME, ensure_schema, get_engine, schema_revision
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import insert_run, save_eligibility, save_profile
from boardwatch.store.queue_state import (
    followup_job_dates,
    manual_job_ids,
    mark_job_skipped,
    skipped_job_ids,
)
from boardwatch.store.tables import (
    app_state,
    application_events,
    applications,
    artifacts,
    board_scans,
    companies,
    job_dispositions,
    jobs,
    posting_events,
    posting_form_questions,
    posting_versions,
    postings,
    profile,
    runs,
)
from boardwatch.tailor.load import scaffold_template
from tests.conftest import as_engine_reads, write_bundled_role_taxonomy

NOW = datetime(2026, 8, 26, 12, 0, 0)

# Empirically pinned against the bundled catalog under `Facts()` / `Policy()`: a `preferred`
# degree row can never decide, so the roll-up is `eligible`; a body that fires no family at all
# reaches the roll-up with zero rows, which abstains rather than clearing by silence.
JD_ELIGIBLE = "Bachelor's degree preferred. We build lovely software in Python."
JD_UNCERTAIN = "We build lovely software."
JD_INELIGIBLE = "Applicants must be authorized to work in the United States."
#: An `uncertain` verdict that still reaches the APPLY lane, which `JD_UNCERTAIN` no longer does:
#: it carries a requirement row, so A3's zero-row hold does not fire, and the abstaining family is
#: `student_status` — a blocker (hence `uncertain`) that is neither a hard family nor
#: `experience_years`, so neither of the two older requirement holds fires either.
JD_UNCERTAIN_STATED = (
    "Candidates must be currently enrolled in a degree program. We build lovely software."
)
#: The one facts/policy pair in this file that can yield `ineligible` at all: every family ships
#: `default_policy: preference`, and only a `blocker` family can produce that verdict (D-319).
BLOCKING_FACTS = Facts(
    work_authorization=WorkAuthFact(status="needs_sponsorship", jurisdiction="us")
)
BLOCKING_POLICY = Policy(families={"work_auth": "blocker"})

PDF_BYTES = b"%PDF-1.7 the real tailored resume"
SECRET_BYTES = b"%PDF-1.7 SECRET-OUTSIDE-THE-ROOT"


# ------------------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    # A software user (T184b): the lane reads the role gate from the user's taxonomy.
    write_bundled_role_taxonomy(tmp_path / "config")


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    out_root = tmp_path / "out"
    queue_root = tmp_path / "queue"
    out_root.mkdir()
    queue_root.mkdir()
    return ApiContext(
        settings=load_settings(),
        out_root=out_root.resolve(),
        queue_root=queue_root.resolve(),
        owner_name="Example Owner",
        platform="darwin",
    )


@dataclass(frozen=True)
class Live:
    server: ReviewServer
    token: str

    @property
    def authority(self) -> str:
        return self.server.deps.authority


@contextmanager
def serving(ctx: ApiContext) -> Iterator[Live]:
    """A real listener on 127.0.0.1, port 0, served from a daemon thread.

    Port 0 rather than a fixed port so parallel workers cannot collide, and because the `Host`
    check has to be exercised against a port the test did not choose in advance.
    """
    token = load_or_create_token(ctx.settings.config_dir)
    server = ReviewServer(("127.0.0.1", 0), ctx=ctx, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Live(server=server, token=token)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def live(ctx: ApiContext, engine: Engine) -> Iterator[Live]:
    # `engine` is requested so the store exists and is migrated before anything is served: the
    # read path opens READ-ONLY and refuses to create a store it was asked only to read.
    with serving(ctx) as running:
        yield running


def test_a_burst_of_connections_is_queued_and_none_is_reset(ctx: ApiContext) -> None:
    """Sixteen connections arrive before the server accepts any; all sixteen are answered."""
    server = ReviewServer(("127.0.0.1", 0), ctx=ctx, token="unused")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    clients = [socket.create_connection(server.server_address[:2], timeout=10) for _ in range(16)]
    try:
        for client in clients:
            client.sendall(b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n")
        thread.start()
        assert [client.recv(8) for client in clients] == [b"HTTP/1.1"] * 16
    finally:
        for client in clients:
            client.close()
        if thread.is_alive():
            server.shutdown()
        server.server_close()


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


def call(
    live: Live,
    path: str,
    *,
    method: str = "GET",
    bearer: str | None = None,
    host: str | None = None,
    extra: dict[str, str] | None = None,
    body: Any | None = None,
) -> Response:
    """One request. `bearer=None` sends no `Authorization` header at all.

    `body` is serialised as JSON and sent with a `Content-Type`, which is what the batch routes
    read. `None` sends no body at all, so every existing caller's request is byte-identical.
    """
    headers = {"Host": live.authority if host is None else host}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    headers.update(extra or {})
    payload = None if body is None else json.dumps(body).encode("utf-8")
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection(live.authority, timeout=15)
    try:
        conn.request(method, path, body=payload, headers=headers)
        raw = conn.getresponse()
        return Response(
            status=raw.status,
            headers={name.lower(): value for name, value in raw.getheaders()},
            body=raw.read(),
        )
    finally:
        conn.close()


# -------------------------------------------------------------------------------------- seeding


def _run(conn: Connection, *, finished: datetime | None = NOW) -> int:
    return int(
        conn.execute(
            insert(runs).values(
                started_at=NOW - timedelta(minutes=20),
                finished_at=finished,
                boards_attempted=3,
                corpus_open=120,  # retained evidence that this legacy fixture is a delivery run
                boards_complete=3,
                postings_seen=120,
                new_count=7,
                status="ok",
            )
        ).inserted_primary_key[0]
    )


def _complete_scan(conn: Connection, company_id: int) -> None:
    """The `board_scans` row that makes a watched board ENUMERATED rather than merely configured.

    Without one, `delivery_queries._status` renders every open posting `unverifiable` (T122):
    absence closure needs a `complete` snapshot, so a board that has never produced one can no
    more retire a posting than an unwatched board can.
    """
    # The NEWEST existing run, not a fresh one: `/api/runs` lists every row, so minting a run
    # per delivery would change what the run tests count.
    existing = conn.execute(select(func.max(runs.c.id))).scalar()
    run_id = _run(conn) if existing is None else int(existing)
    conn.execute(
        insert(board_scans).values(
            run_id=run_id, company_id=company_id, started_at=NOW, finished_at=NOW,
            status="complete", postings_listed=1,
        )
    )


def _deliver(
    conn: Connection,
    key: str,
    *,
    body: str = JD_ELIGIBLE,
    job_id: int | None = None,
    pdf_uri: str | None = None,
    run_id: int | None = None,
    delivered_at: datetime = NOW,
    title: str = "Software Engineer",
    watched: bool = True,
    locations: list[str] | None = None,
    judge: bool = True,
    facts: Facts | None = None,
    policy: Policy | None = None,
    provider: str = "greenhouse",
    url: str = "https://boards.test/apply",
) -> tuple[int, int]:
    """One delivered lead: company, job, posting, frozen version, tailored artifact.

    `judge=True` writes a real evaluation of `body`, which is what puts the lead in the apply
    lane: since A3 a lead with no current evaluation routes to `_review`, because nothing cleared
    it. These fixtures used to leave every verdict `None` and rely on that fail-open.

    Pass `facts`/`policy` when the test stores a non-default identity — the evaluation has to be
    written under the identity `current_identity` will recompute, or it does not govern and the
    lead reads as unevaluated. `judge=False` is for a test that is ABOUT the unevaluated case.
    """
    company_id = int(
        conn.execute(
            insert(companies).values(
                name=f"Acme {key}",
                provider=provider,
                slug=f"acme-{key}",
                source="user",
                watched=watched,
            )
        ).inserted_primary_key[0]
    )
    _complete_scan(conn, company_id)
    job = job_id
    if job is None:
        job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    posting_id = int(
        insert_posting(conn,
                company_id=company_id,
                job_id=job,
                provider_posting_id=key,
                title=title,
                normalized_title=title.casefold(),
                url=url,
                locations_json=locations if locations is not None else ["Boston, MA"],
                remote_policy="remote",
                posted_at=NOW - timedelta(days=3),
                first_seen_at=NOW,
                last_seen_at=NOW,
                status="open",
                consecutive_missing=0,
                content_hash=f"hash-{key}",
                body_text=body,
            )
    )
    version_id = int(
        conn.execute(
            insert(posting_versions).values(
                posting_id=posting_id,
                content_hash=f"v-{key}",
                body_text=body,
                captured_at=NOW,
                capture_reason="new",
            )
        ).inserted_primary_key[0]
    )
    conn.execute(
        insert(artifacts).values(
            posting_version_id=version_id,
            kind="resume_tailored",
            uri=f"/out/{key}/tailored-{posting_id}.typ",
            generator="boardwatch.tailor",
            media_type="text/x-tex",
            meta_json={"pdf_uri": pdf_uri},
            created_at=delivered_at,
            run_id=run_id,
        )
    )
    if judge:
        # The profile too: `current_identity` reads the STORE, and with no profile saved it is
        # `(None, None)` — every verdict comes back `None` however many evaluations were written.
        # `save_profile` keys by content, so the callers that already store the same profile keep
        # the same identity.
        _profile(conn, facts=facts, policy=policy)
        _judge(conn, posting_id, body, facts=facts, policy=policy)
    return posting_id, job


def _judge(
    conn: Connection,
    posting_id: int,
    body: str,
    *,
    facts: Facts | None = None,
    policy: Policy | None = None,
) -> str:
    """A real deterministic evaluation under the LIVE profile's identity.

    Through `evaluate` + `write_evaluation` rather than hand-inserted ledger rows: a hand-written
    `profile_hash` would read back under any implementation that hand-wrote the same constant,
    which is exactly the vacuous shape this has to avoid.
    """
    catalog = load_rules(load_settings().config_dir)
    version_id = int(
        conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
        ).scalar_one()
    )
    used_facts = as_engine_reads(Facts() if facts is None else facts, load_settings().config_dir)
    used_policy = Policy() if policy is None else policy
    result = evaluate(body, used_facts, used_policy, catalog)
    write_evaluation(
        conn,
        posting_version_id=version_id,
        identity=build_identity(
            posting_version_id=version_id,
            facts=used_facts,
            policy=used_policy,
            catalog=catalog,
            declared_fields=declared_fields(),
        ),
        result=result,
    )
    return result.verdict


def _gate(
    conn: Connection,
    posting_id: int,
    body: str,
    decision: str,
    *,
    facts: Facts | None = None,
    policy: Policy | None = None,
    seniority_fit: str = "unclear",
    target_band: str = "any",
) -> None:
    """One FINAL-GATE verdict for `posting_id`'s current version, under the live identity.

    Through `record_gate_verdict` rather than a hand-inserted `engine_kind='llm'` row: the read
    behind `QueueRow.judge_verdict` is scoped to `engine_version LIKE 'final_gate:%'`, so a
    hand-written version constant here would read back under any implementation that hand-wrote
    the same constant — the vacuous shape `_judge` above avoids for the same reason.

    `confidence="low"` and `reason=None` keep an `ineligible` decision on the fail-open path
    (`accept_oracle_verdict` downgrades it to `uncertain`), which is why no caller below asks this
    for an `ineligible`.
    """
    catalog = load_rules(load_settings().config_dir)
    version_id = int(
        conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
        ).scalar_one()
    )
    record_gate_verdict(
        conn,
        posting_version_id=version_id,
        jd_text=body,
        facts=as_engine_reads(Facts() if facts is None else facts, load_settings().config_dir),
        policy=Policy() if policy is None else policy,
        catalog=catalog,
        verdict=OracleVerdict(
            label="synthetic",
            decision=decision,
            reason=None,
            evidence="",
            confidence="low",
            seniority_fit=seniority_fit,
        ),
        # The configured judge, as the daily stage writes it: the seniority read matches only
        # a reading this model reached (T152), and a row naming no model holds nothing.
        model=load_settings().gate.model,
        target_band=target_band,
    )


def _profile(conn: Connection, *, facts: Facts | None = None, policy: Policy | None = None) -> None:
    """The default pair is `None`/`None`, which leaves eligibility unsaved exactly as before —
    every existing caller keeps its current identity. Pass both to store a policy that can
    actually block."""
    save_profile(
        conn,
        text="resume",
        target_titles=["software engineer"],
        exclude_titles=[],
        locations=["Boston, MA"],
        remote_only=False,
        skills=["python"],
        taxonomy_version="v1",
        resume_max_pages=1,
        target_countries=["USA"],
    )
    if facts is not None and policy is not None:
        save_eligibility(
            conn, facts_json=facts_payload(facts), policy_json=policy.model_dump(mode="json")
        )


def _undelivered(conn: Connection, key: str, *, title: str = "Data Engineer") -> int:
    """A company and a posting with NO tailored artifact, returning the posting's canonical job.

    This is the shape of the applications imported from another tool's history: `import_history`
    matches a row against a real posting, so the job EXISTS, but nothing ever tailored a résumé
    for it — so the delivery queue never offered it and there is no `posting_id` for the web page
    to key a PDF or an unmark on.
    """
    company_id = int(
        conn.execute(
            insert(companies).values(
                name=f"Acme {key}",
                provider="greenhouse",
                slug=f"acme-{key}",
                source="user",
                watched=True,
            )
        ).inserted_primary_key[0]
    )
    _complete_scan(conn, company_id)
    job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    insert_posting(conn,
            company_id=company_id,
            job_id=job,
            provider_posting_id=key,
            title=title,
            normalized_title=title.casefold(),
            url="https://careers.acme.test/apply",
            locations_json=["Austin, TX"],
            remote_policy="remote",
            posted_at=NOW - timedelta(days=9),
            first_seen_at=NOW,
            last_seen_at=NOW,
            status="open",
            consecutive_missing=0,
            content_hash=f"hash-{key}",
            body_text=JD_ELIGIBLE,
        )
    return job


def _queue_folders(base: Path) -> list[str]:
    """Lead folders directly under `base`, sorted. Drain directories and dotfiles are not leads."""
    if not base.is_dir():
        return []
    return sorted(
        path.name
        for path in base.iterdir()
        if path.is_dir() and not path.name.startswith(".") and path.name not in DRAIN_DIRS
    )


def _event_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(application_events)).scalar_one())


# ------------------------------------------------------------------------------ authentication


def test_an_api_request_needs_a_bearer_token_and_the_same_request_with_one_succeeds(
    live: Live, engine: Engine
) -> None:
    """Both halves in one test on purpose: a server that answered 401 to everything would pass
    the refusal alone, and a test that only asserted the refusal could never tell them apart."""
    with engine.begin() as conn:
        _deliver(conn, "one")

    refused = call(live, "/api/queue", bearer=None)
    assert refused.status == 401
    assert b"posting_id" not in refused.body

    allowed = call(live, "/api/queue", bearer=live.token)
    assert allowed.status == 200
    assert len(allowed.json()["rows"]) == 1


def test_a_wrong_token_is_refused(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        _deliver(conn, "one")

    assert call(live, "/api/queue", bearer="not-the-token").status == 401
    # The token really is the discriminator, not the presence of any Authorization header.
    assert call(live, "/api/queue", bearer=live.token).status == 200


def test_a_token_in_the_query_string_is_never_accepted(live: Live, engine: Engine) -> None:
    """A query string reaches server logs, browser history and the `Referer` of every link on
    the page. Accepting it "as a convenience" would undo the reason the client keeps the token in
    the fragment and calls `history.replaceState`."""
    with engine.begin() as conn:
        _deliver(conn, "one")

    smuggled = call(live, f"/api/queue?token={live.token}", bearer=None)
    assert smuggled.status == 401
    assert b"rows" not in smuggled.body
    # The SAME path with the header set is served, so the 401 above is about where the token was
    # and not about the query string being an unroutable path.
    assert call(live, f"/api/queue?token={live.token}", bearer=live.token).status == 200


# ---------------------------------------------------------------------------- bind, host, origin


def test_a_non_loopback_bind_is_refused_before_a_socket_exists(ctx: ApiContext) -> None:
    """Refused, not warned about. The whole threat model rests on the socket being unreachable
    from the network, and `NonLoopbackBindError` is raised before `super().__init__` binds."""
    for host in ("0.0.0.0", "192.168.1.20", "::1", "localhost"):
        with pytest.raises(NonLoopbackBindError):
            ReviewServer((host, 0), ctx=ctx, token="t")
        with pytest.raises(NonLoopbackBindError):
            build_server(ctx=ctx, token="t", host=host, port=0)

    # The control: the one permitted address really does bind, so the refusals above are about
    # the address and not about the server being unable to start at all.
    server = ReviewServer(("127.0.0.1", 0), ctx=ctx, token="t")
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_a_host_header_for_another_name_is_rejected(live: Live, engine: Engine) -> None:
    """The other half of the rebinding defence: a page on `evil.test` whose name resolves to
    127.0.0.1 reaches this socket, and the request it sends carries `Host: evil.test`."""
    with engine.begin() as conn:
        _deliver(conn, "one")
    port = live.server.server_address[1]

    rebound = call(live, "/api/queue", bearer=live.token, host=f"evil.test:{port}")
    assert rebound.status == 403
    assert b"rows" not in rebound.body
    # `localhost` is refused too: the bound authority is the literal address, and widening the
    # check to "any name that resolves to loopback" is the check being deleted.
    assert call(live, "/api/queue", bearer=live.token, host=f"localhost:{port}").status == 403
    assert call(live, "/api/queue", bearer=live.token).status == 200


def test_a_cross_origin_request_is_rejected_and_a_preflight_is_not_served(
    live: Live, engine: Engine
) -> None:
    with engine.begin() as conn:
        _deliver(conn, "one")

    foreign = call(live, "/api/queue", bearer=live.token, extra={"Origin": "https://evil.test"})
    assert foreign.status == 403

    preflight = call(live, "/api/queue", method="OPTIONS", bearer=None)
    assert preflight.status == 405
    # Answering a preflight is what would make the cross-origin request possible, so not one
    # CORS header may be present.
    assert not [name for name in preflight.headers if name.startswith("access-control-")]

    same = call(
        live,
        "/api/queue",
        bearer=live.token,
        extra={"Origin": f"http://{live.authority}"},
    )
    assert same.status == 200


# --------------------------------------------------------------------------------------- headers


def test_an_api_response_carries_the_csp_and_referrer_policy_headers(
    live: Live, engine: Engine
) -> None:
    """Asserted on a response that carries the real payload, so a handler returning a hardcoded
    `{}` with the right headers could not pass."""
    with engine.begin() as conn:
        _deliver(conn, "one")

    response = call(live, "/api/queue", bearer=live.token)
    assert response.status == 200
    assert len(response.json()["rows"]) == 1
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert "unsafe-inline" not in response.headers["content-security-policy"]
    assert "http:" not in response.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_the_index_document_needs_no_token_and_carries_no_meta_csp(live: Live) -> None:
    """The token arrives in the FRAGMENT, which a browser never sends, so the document itself
    cannot be token-guarded — and the policy therefore has to be a response header. A
    `<meta http-equiv>` policy would also govern the dev server's inline react-refresh preamble
    and break `npm run dev`, which is why its absence from the built HTML is asserted here."""
    response = call(live, "/", bearer=None)
    assert response.status == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert b'<div id="root">' in response.body
    # Comments stripped first: the built document explains in a comment WHY it carries no meta
    # policy, so a naive substring check would trip over the explanation.
    uncommented = re.sub(rb"<!--.*?-->", b"", response.body, flags=re.DOTALL)
    assert b"http-equiv" not in uncommented


def test_an_asset_name_with_a_path_segment_is_not_served(live: Live) -> None:
    assert call(live, "/assets/../../etc/passwd", bearer=None).status == 404
    assert call(live, "/assets/..%2f..%2findex.html", bearer=None).status == 404

    # The control: a real asset from the committed bundle IS served, so the 404s above are about
    # the names and not about `/assets/` being unrouted.
    names = sorted(path.name for path in (static_root() / "assets").iterdir())
    assert names, "the committed bundle has no assets to serve"
    served = call(live, f"/assets/{names[0]}", bearer=None)
    assert served.status == 200
    assert served.body


# ------------------------------------------------------------------------------------------- PDF


def test_a_pdf_inside_the_output_root_streams_inline_with_a_human_filename(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    pdf = ctx.out_root / "2026-08-26" / "acme" / "tailored-1.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(PDF_BYTES)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    response = call(live, f"/api/pdf/{posting_id}", bearer=live.token)
    assert response.status == 200
    assert response.body == PDF_BYTES
    assert response.headers["content-type"] == "application/pdf"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("inline;")
    # The human-readable name, not `tailored-<id>.pdf`: the owner is about to paste this into an
    # employer's upload dialog.
    assert "Example_Owner_Acme_one_Software_Engineer.pdf" in disposition


def test_a_pdf_path_outside_the_output_root_is_refused_and_never_read(
    live: Live, ctx: ApiContext, engine: Engine, tmp_path: Path
) -> None:
    """A real traversal, constructed the way a corrupted or hand-edited `artifacts` row would
    express one: the stored `pdf_uri` climbs out of the output root with a `..` segment, and the
    file it names genuinely exists and genuinely holds bytes this endpoint must never return.

    A SIBLING whose name merely starts with the root's is the second case, and it is the one a
    string-prefix containment check gets wrong: `<tmp>/out-evil` starts with `<tmp>/out` as a
    string and is not inside it. Without this case, `str.startswith` and `is_relative_to` are
    indistinguishable here — measured, a prefix-comparison mutant passed the `..` case alone.
    """
    secret = tmp_path / "secret" / "stolen.pdf"
    secret.parent.mkdir()
    secret.write_bytes(SECRET_BYTES)
    escaping = f"{ctx.out_root}{os.sep}..{os.sep}secret{os.sep}stolen.pdf"
    assert Path(escaping).resolve() == secret.resolve(), "the traversal must actually resolve"

    sibling = tmp_path / f"{ctx.out_root.name}-evil" / "stolen.pdf"
    sibling.parent.mkdir()
    sibling.write_bytes(SECRET_BYTES)
    assert str(sibling).startswith(str(ctx.out_root)), "the sibling must share the root's prefix"

    inside = ctx.out_root / "2026-08-26" / "acme" / "tailored-2.pdf"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(PDF_BYTES)

    with engine.begin() as conn:
        escaped_id, _ = _deliver(conn, "escaped", pdf_uri=escaping)
        sibling_id, _ = _deliver(conn, "sibling", pdf_uri=str(sibling))
        contained_id, _ = _deliver(conn, "contained", pdf_uri=str(inside))

    for refused_id in (escaped_id, sibling_id):
        refused = call(live, f"/api/pdf/{refused_id}", bearer=live.token)
        assert refused.status == 403, f"posting {refused_id} was not refused"
        assert SECRET_BYTES not in refused.body
        assert b"SECRET" not in refused.body

    # The same endpoint, the same shape of row, a path inside the root: served. Without this the
    # 403 above would also pass against an endpoint that refused every PDF.
    allowed = call(live, f"/api/pdf/{contained_id}", bearer=live.token)
    assert allowed.status == 200
    assert allowed.body == PDF_BYTES

    rows = {
        row["posting_id"]: row for row in call(live, "/api/queue", bearer=live.token).json()["rows"]
    }
    # A row must not advertise a PDF the endpoint would refuse: that is a button that only fails.
    assert rows[escaped_id]["pdf_available"] is False
    assert rows[sibling_id]["pdf_available"] is False
    assert rows[contained_id]["pdf_available"] is True


# ------------------------------------------------------------------- live score, role, coverage


def test_the_rows_arrive_ranked_and_carry_no_rank_field(live: Live, engine: Engine) -> None:
    """Rank is the array POSITION, so the array has to be ordered — and there must be no `rank`
    field that could disagree with the order describing it.

    The two leads are delivered in the OPPOSITE order to their scores, so an implementation that
    returned `delivered_unapplied`'s most-recent-delivery-first order unchanged fails here.

    BOTH titles are software, so both sit in the apply lane and the ordering is actually
    exercised. The weaker lead used to be a "Data Entry Clerk", which the D-332 split now routes
    to `review` — that would have left ONE row here and an assertion that could not fail. The gap
    has to come from the title rather than the body: `JD_ELIGIBLE` and `JD_UNCERTAIN` score
    IDENTICALLY against this fixture profile (0.719 both, coverage `None`), so a body-derived gap
    would have been the vacuous version of the same mistake.
    """
    with engine.begin() as conn:
        _profile(conn)
        wanted, _ = _deliver(
            conn, "swe", title="Software Engineer", delivered_at=NOW - timedelta(days=2)
        )
        unwanted, _ = _deliver(conn, "swe2", title="Software Developer", delivered_at=NOW)

    rows = call(live, "/api/queue", bearer=live.token).json()["rows"]
    assert [row["posting_id"] for row in rows] == [wanted, unwanted]
    assert rows[0]["score"] is not None
    assert rows[0]["score"] > rows[1]["score"]
    assert "rank" not in rows[0]
    # The `why` line comes from the shipped explainer, not from a sentence composed here.
    assert rows[0]["why"]


def test_the_queue_payload_reports_unverifiable_for_an_unenumerated_board(
    live: Live, engine: Engine
) -> None:
    """The wire is where the label has to arrive: the frontend never re-derives it.

    Asserted through the HTTP layer and on BOTH endpoints, because the row and the detail pane
    are separately serialized and a lead that read `unverifiable` in the list and `open` in the
    pane would be worse than either alone.
    """
    with engine.begin() as conn:
        unwatched, _ = _deliver(conn, "unwatched", watched=False)
        watched, _ = _deliver(conn, "watched", watched=True)

    rows = {
        row["posting_id"]: row for row in call(live, "/api/queue", bearer=live.token).json()["rows"]
    }
    assert rows[unwatched]["status"] == "unverifiable"
    assert rows[watched]["status"] == "open"

    pane = call(live, f"/api/queue/{unwatched}", bearer=live.token).json()
    assert pane["row"]["status"] == "unverifiable"


def test_off_target_carries_the_role_gates_own_matched_text_and_uncertain_is_not_a_veto(
    live: Live, engine: Engine
) -> None:
    """The badge has to be traceable to the words that caused it, and `uncertain` must not wear
    it.

    `off_target` comes from `role_verdict`, never from a title pattern written in the API — a
    second opinion about a shipped gate is a wrong one. And `uncertain` is not a veto: about a
    third of the delivered set classifies that way, so badging it "off target" would assert a
    decision the gate declined to make. "Tax CPA" is exactly that shape — a title that looks
    off-target to a human and that the gate deliberately does not reject.

    Both of those still hold, and the D-332 split is why they now MATTER. `off_target` is
    `out_of_field` ONLY, while `review_gate.lane` demotes anything not positively `in_field` — so the
    vetoed nurse and the uncertain CPA land in the SAME list and only one of them wears a badge.
    That is exactly why the review lane had to become its own list rather than a flag: the flag
    cannot describe the lane, and reading `off_target` as "this is a review lead" would miss
    every `uncertain` one.
    """
    with engine.begin() as conn:
        vetoed, _ = _deliver(conn, "nurse", title="Registered Nurse Practitioner")
        unsure, _ = _deliver(conn, "cpa", title="Tax CPA")
        software, _ = _deliver(conn, "swe", title="Software Engineer")

    payload = call(live, "/api/queue", bearer=live.token).json()
    rows = {row["posting_id"]: row for row in payload["rows"]}
    review = {row["posting_id"]: row for row in payload["review"]}

    # The apply lane holds the software lead and NOTHING else.
    assert set(rows) == {software}
    assert set(review) == {vetoed, unsure}
    assert payload["counts"]["review"] == 2
    assert payload["counts"]["in_queue"] == 1

    assert review[vetoed]["off_target"] is True
    # The gate's own reason string, carrying the text it matched in quotes.
    assert review[vetoed]["off_target_reason"] == 'not software (matched "Nurse")'

    # The uncertain lead is in review WITHOUT a badge — the flag and the lane are not the same
    # question, and this is the pair that proves it.
    assert review[unsure]["off_target"] is False
    assert review[unsure]["off_target_reason"] is None
    assert rows[software]["off_target"] is False
    assert rows[software]["off_target_reason"] is None


def test_every_review_row_names_which_reason_held_it_and_apply_rows_carry_none(
    live: Live, engine: Engine
) -> None:
    """`review_reason` on the wire, one member per branch of `review_gate.classify`.

    Before it existed the only marker a review row could carry was `off_target`, which is
    `out_of_field` ALONE — so a lead held for a confirmed non-US location, and a lead held because the
    role gate would not positively call its title software, both rendered indistinguishable from a
    clean one. All three cases are asserted together here, because the defect was not any single
    missing string: it was that two of the three lanes' reasons had nowhere to travel.

    The apply row is in the same assertion for the same reason. `review_reason` being `None`
    exactly off the review lane is what lets the page treat the field and the list as one fact
    rather than two that happen to agree.
    """
    with engine.begin() as conn:
        foreign, _ = _deliver(
            conn, "vilnius", title="Software Engineer", locations=["Kaunas, Lithuania"]
        )
        vetoed, _ = _deliver(conn, "nurse", title="Registered Nurse Practitioner")
        unconfirmed, _ = _deliver(conn, "cpa", title="Tax CPA")
        software, _ = _deliver(conn, "swe", title="Software Engineer")

    payload = call(live, "/api/queue", bearer=live.token).json()
    rows = {row["posting_id"]: row for row in payload["rows"]}
    review = {row["posting_id"]: row for row in payload["review"]}

    assert set(review) == {foreign, vetoed, unconfirmed}
    assert review[foreign]["review_reason"] == "non_us_location"
    assert review[vetoed]["review_reason"] == "role_vetoed"
    assert review[unconfirmed]["review_reason"] == "role_unconfirmed"

    # The abstain is NOT folded into the veto. These two are in the same list and only one of
    # them is a decision the role gate made.
    assert review[unconfirmed]["review_reason"] != review[vetoed]["review_reason"]
    # And it is not reachable through `off_target`, which is why the field had to exist: two of
    # the three held leads wear no badge at all.
    assert review[foreign]["off_target"] is False
    assert review[unconfirmed]["off_target"] is False

    assert set(rows) == {software}
    assert rows[software]["review_reason"] is None

    # The detail pane serializes a row with no list around it, so the field has to survive there
    # too — that endpoint is where the pane would otherwise have to guess.
    pane = call(live, f"/api/queue/{foreign}", bearer=live.token).json()
    assert pane["row"]["review_reason"] == "non_us_location"


def test_a_review_lead_is_listed_not_dropped_and_the_band_reconciles(
    live: Live, engine: Engine
) -> None:
    """A review lead is WORK, so it must appear somewhere on the wire.

    `_ineligible` is an exclusion and is only counted; `_review` is a second location and is
    LISTED. Getting these two confused would silently hide about a third of the delivered set
    behind a folder the page never mentions. The band has to reconcile too: `in_queue` counts the
    apply lane alone, so without `review` the difference between it and the delivered set is an
    unexplained remainder — the same defect D-321 fixed for `ineligible`.
    """
    with engine.begin() as conn:
        _profile(conn, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
        # `JD_ELIGIBLE` rather than `JD_UNCERTAIN` for both, so the TITLE is the only difference
        # that decides the lane. `JD_UNCERTAIN` carries no requirement row at all, which since A3
        # holds a lead on its own — both leads would land in `review` and `in_queue` would be 0,
        # which is a true count of a fixture that no longer exercises the role gate.
        software, _ = _deliver(
            conn,
            "swe",
            title="Software Engineer",
            body=JD_ELIGIBLE,
            facts=BLOCKING_FACTS,
            policy=BLOCKING_POLICY,
        )
        held, _ = _deliver(
            conn,
            "nurse",
            title="Registered Nurse Practitioner",
            body=JD_ELIGIBLE,
            facts=BLOCKING_FACTS,
            policy=BLOCKING_POLICY,
        )
        rejected, _ = _deliver(
            conn,
            "noauth",
            title="Software Engineer",
            body=JD_INELIGIBLE,
            facts=BLOCKING_FACTS,
            policy=BLOCKING_POLICY,
        )
        # The premise, stated out loud rather than assumed: if the engine stops calling this
        # body ineligible, THIS fails instead of the counts passing vacuously.
        assert (
            _judge(conn, rejected, JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
            == "ineligible"
        )

    payload = call(live, "/api/queue", bearer=live.token).json()
    counts = payload["counts"]
    listed = {row["posting_id"] for row in payload["rows"]} | {
        row["posting_id"] for row in payload["review"]
    }
    # The ineligible lead is the ONLY one that may be absent from both lists.
    assert listed == {software, held}
    assert rejected not in listed
    assert counts["ineligible"] == 1
    assert counts["review"] == 1
    assert counts["in_queue"] == 1


def test_a_lead_whose_JD_states_no_requirement_is_listed_under_review_with_that_reason(
    live: Live, engine: Engine
) -> None:
    """A3 through the API, which is a DIFFERENT call site from the folder tree's (D-332).

    `JD_UNCERTAIN` carries no requirement at all, so a real evaluation of it produces zero rows —
    the 521-lead population. Both halves are asserted because they fail differently: dropping the
    new argument from `queue_payload`'s lane calls puts the lead back in `rows`, and dropping it
    from `_row_json`'s `classify` call leaves the row listed under `review` with a reason drawn
    from a branch that did not hold it.

    The control is the SAME shape with a stated requirement, which stays in `rows` — so the
    routing is attributable to the empty extraction and not to the body being short.
    """
    with engine.begin() as conn:
        silent, _ = _deliver(conn, "silent", body=JD_UNCERTAIN)
        stated, _ = _deliver(conn, "stated", body=JD_UNCERTAIN_STATED)
        assert _judge(conn, silent, JD_UNCERTAIN) == "uncertain"
        assert _judge(conn, stated, JD_UNCERTAIN_STATED) == "uncertain"

    payload = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in payload["rows"]] == [stated]
    review = {row["posting_id"]: row for row in payload["review"]}
    assert silent in review
    assert review[silent]["review_reason"] == "no_requirements_found"
    assert payload["counts"]["review"] == 1


def test_an_unevaluated_lead_is_listed_under_review_as_unevaluated(
    live: Live, engine: Engine
) -> None:
    """The third case, through the API: nothing has judged this lead under the live profile.

    `judge=False` is what makes it real — the fixture stores a profile but writes no evaluation,
    which is the 34-lead population. Its reason must be `unevaluated` and not
    `no_requirements_found`: the two are separate members precisely because this one is transient.
    """
    with engine.begin() as conn:
        _profile(conn)
        unjudged, _ = _deliver(conn, "unjudged", judge=False)

    payload = call(live, "/api/queue", bearer=live.token).json()
    assert payload["rows"] == []
    review = {row["posting_id"]: row for row in payload["review"]}
    assert review[unjudged]["verdict"] is None
    assert review[unjudged]["review_reason"] == "unevaluated"


def test_a_closed_lead_leaves_both_lists_and_is_counted_as_closed_not_ineligible(
    live: Live, engine: Engine
) -> None:
    """The page has to mirror the folder tree, and the mirror is where it silently breaks.

    A closed lead drains to `_closed` on disk. If the page keeps deriving `ineligible` as "the
    delivered set minus what is listed", the same lead is reported as ineligible here while
    sitting in `_closed` there — a page and a folder tree disagreeing about one lead, which is
    the single failure `queue_payload` is arranged against.

    `counts["ineligible"] == 0` is the assertion that carries the test. Without it every arm
    below still passes when the closed lead is miscounted, because it is absent from both lists
    either way — absence is exactly what the two remainders have in common.
    """
    with engine.begin() as conn:
        live_lead, _ = _deliver(conn, "live", title="Software Engineer")
        dead_lead, _ = _deliver(conn, "dead", title="Software Engineer")
        conn.execute(update(postings).where(postings.c.id == dead_lead).values(status="closed"))

    payload = call(live, "/api/queue", bearer=live.token).json()
    counts = payload["counts"]
    listed = {row["posting_id"] for row in payload["rows"]} | {
        row["posting_id"] for row in payload["review"]
    }
    assert listed == {live_lead}, "the closed lead is still being listed as work"
    assert counts["closed"] == 1
    assert counts["ineligible"] == 0, "a closed lead was counted as an eligibility rejection"
    assert counts["review"] == 0
    assert counts["in_queue"] == 1


def test_an_unverifiable_lead_is_never_counted_as_closed(live: Live, engine: Engine) -> None:
    """The fail-open direction, on the wire.

    `unverifiable` means open on a board nothing enumerates (D-324). It is one `status` value
    away from `closed` and a drain keyed on `!= "open"` would sweep it, so the page is asserted
    to keep it as listed work — the arm that the closed-lead test above cannot see.
    """
    with engine.begin() as conn:
        unverifiable, _ = _deliver(conn, "unwatched", title="Software Engineer", watched=False)

    payload = call(live, "/api/queue", bearer=live.token).json()
    rows = {row["posting_id"]: row for row in payload["rows"]}
    assert rows[unverifiable]["status"] == "unverifiable", "premise: the label must be reached"
    assert payload["counts"]["closed"] == 0
    assert payload["counts"]["in_queue"] == 1


def test_coverage_is_a_live_fraction_and_thin_jd_is_derived_from_it(
    live: Live, engine: Engine
) -> None:
    """`thin_jd` is `coverage.fraction is None` and nothing else.

    Both halves are asserted against the same résumé in the same request: a JD carrying a
    recognised requirement term yields a real fraction and `thin_jd: false`, and a JD carrying
    none yields `null` and `thin_jd: true`. An implementation that reported `0.0` for the second
    would be claiming "your résumé covers none of this" about a JD that asked for nothing, and
    an implementation that reported `null` for both would fail the first.
    """
    resume = live.server.deps.ctx.settings.config_dir / "resume.yaml"
    resume.parent.mkdir(parents=True, exist_ok=True)
    resume.write_text(scaffold_template(), encoding="utf-8")

    with engine.begin() as conn:
        measured, _ = _deliver(conn, "python", body=JD_ELIGIBLE)
        thin, _ = _deliver(conn, "thin", body=JD_UNCERTAIN)

    # Both lists: `thin_jd` is a property of the JD, not of the lane, and a JD with no recognised
    # requirement is exactly the lead A3 now holds for review — so the thin one is under `review`.
    payload = call(live, "/api/queue", bearer=live.token).json()
    rows = {row["posting_id"]: row for row in payload["rows"] + payload["review"]}

    assert rows[measured]["thin_jd"] is False
    assert rows[measured]["coverage"] == 1.0

    assert rows[thin]["thin_jd"] is True
    assert rows[thin]["coverage"] is None

    # Non-vacuity, read on the surface the PAGE takes the terms from: the measured lead's detail
    # lists covered terms and none missing, which is what a fraction of 1.0 claims, and the thin
    # one lists no coverage terms at all — a fraction of 1.0 over nothing would be the same number
    # about a different thing. (The row itself carries the fraction alone; the term lists live on
    # the detail payload, where `_requirements_json` puts them.)
    assert _detail_coverage_terms(live, measured)[0], "premise: something was recognised"
    assert _detail_coverage_terms(live, measured)[1] == []
    assert _detail_coverage_terms(live, thin) == ([], [])


def _detail_coverage_terms(live: Live, posting_id: int) -> tuple[list[str], list[str]]:
    """The covered and missing résumé terms as the page receives them: the `rule`-less entries of
    the detail payload's requirement list, which is where `_requirements_json` puts them."""
    entries = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()["requirements"]
    terms = [entry for entry in entries if entry["rule"] is None]
    return (
        [entry["requirement"] for entry in terms if entry["covered"]],
        [entry["requirement"] for entry in terms if not entry["covered"]],
    )


def test_the_row_payload_carries_no_coverage_detail(live: Live, engine: Engine) -> None:
    """`coverage_detail` was serialised on every row and read by nothing.

    The covered/missing terms the client actually renders come from `_requirements_json` on the
    DETAIL payload; `QueueRow` in `web/src/api/types.ts` never declared this key, so the lists were
    built and shipped for every row of every render and then dropped on the floor. Asserted as an
    ABSENT key rather than a null, because a null would still be a field the client could start
    reading.
    """
    resume = live.server.deps.ctx.settings.config_dir / "resume.yaml"
    resume.parent.mkdir(parents=True, exist_ok=True)
    resume.write_text(scaffold_template(), encoding="utf-8")
    with engine.begin() as conn:
        posting_id, _ = _deliver(conn, "python", body=JD_ELIGIBLE)

    payload = call(live, "/api/queue", bearer=live.token).json()
    (row,) = [r for r in payload["rows"] + payload["review"] if r["posting_id"] == posting_id]
    detail_row = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()["row"]

    assert "coverage_detail" not in row
    assert "coverage_detail" not in detail_row
    # The information is not lost: it reaches the page through the detail's requirement list.
    assert _detail_coverage_terms(live, posting_id)[0]


# ------------------------------------------------------------------------------- a locked store


def test_a_locked_store_answers_503_without_stalling(
    live: Live, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bounded retry and then 503 — not a five-second stall ending in a traceback.

    The lock is a real `BEGIN EXCLUSIVE` on a second connection, so the write genuinely gets
    SQLITE_BUSY rather than a simulated one.

    The discriminator is the BUDGET THE WRITE PATH ASKED FOR, asserted directly, not inferred from
    a stopwatch. The wrong implementation this guards against is one that inherited `get_engine`'s
    5000 ms default; spying on `get_engine` names that difference exactly (300 ms x 3 attempts
    against 5000 ms) instead of hoping a wall-clock bound lands between them.

    It did not. The real budget is `WRITE_ATTEMPTS * WRITE_BUSY_TIMEOUT_MS` = 900 ms, but three
    engine construct/dispose cycles dominate it, so a loaded macOS runner measured 3.01-3.15 s
    against a 3.0 s bound and `main` went red on all three macOS jobs at once. The bound was never
    load-sensitive in a useful way: it sat on top of the true elapsed while the implementation it
    rejects is ~15 s away. The clock assertion therefore STAYS, as a generous backstop against a
    genuine stall, and moves to 8 s — still less than the ~15 s the 5000 ms version would take, so
    nothing is given up.
    """
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    asked: list[int | None] = []
    real_get_engine = server_mod.get_engine

    def spy_get_engine(data_dir: Path, busy_timeout_ms: int | None = None, **kw: object) -> Any:
        asked.append(busy_timeout_ms)
        return real_get_engine(data_dir, busy_timeout_ms=busy_timeout_ms, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(server_mod, "get_engine", spy_get_engine)

    locker = sqlite3.connect(str(tmp_path / "data" / DB_FILENAME), timeout=0.05)
    locker.isolation_level = None
    locker.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        refused = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
        elapsed = time.monotonic() - started
        assert refused.status == 503
        assert b"Traceback" not in refused.body
        # The real discriminator: the write path asked for the BOUNDED budget on every attempt,
        # never `get_engine`'s 5000 ms default.
        # The count is a LITERAL 3, not `WRITE_ATTEMPTS`. Comparing against the constant put it on
        # both sides of the assertion, so collapsing the retry budget to 1 moved the expectation
        # with it and the test passed against the mutant. The budget stays a constant — tuning it
        # is legitimate — but the number of attempts is the contract this test pins.
        assert asked == [WRITE_BUSY_TIMEOUT_MS] * 3, asked
        # A generous backstop against a genuine stall. 8 s is far below the ~15 s the 5000 ms
        # version would take, so widening it from 3 s gives up no discriminating power.
        assert elapsed < 8.0, f"a contended write took {elapsed:.2f}s"
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # The control: with the lock released the very same request succeeds, so the 503 was about
    # contention and not about the endpoint being broken.
    allowed = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert allowed.status == 200
    assert allowed.json()["outcome"] == "created"


def _snapshot_conflict(data_dir: Path) -> OperationalError:
    """One real `SQLITE_BUSY_SNAPSHOT`, built the way the pipeline suite already builds it
    (`test_two_writer_concurrency.py:90`): a DEFERRED read-then-write whose snapshot an unrelated
    commit invalidates.

    Not a hand-made exception. The whole point is that the driver's message here is `database is
    locked` — the same prose a genuine busy-timeout expiry produces — while the code is not 5.
    """
    eng = get_engine(data_dir)
    ensure_schema(eng)
    with pytest.raises(OperationalError) as caught:
        with eng.begin() as conn:
            # The read half: this is what takes the snapshot.
            conn.execute(select(func.count()).select_from(app_state)).one()
            with eng.connect() as lane:
                lane.execute(insert(app_state).values(key="lane", value="x"))
                lane.commit()
            conn.execute(insert(app_state).values(key="write", value="x"))
    return caught.value


def test_a_snapshot_conflict_is_classified_as_retryable_contention(tmp_path: Path) -> None:
    """`_is_locked` decides whether the web write path retries, and a snapshot conflict is the
    one form of contention it will actually meet: every route reads before it writes.

    Asserted on the extended result code, never on the message. `database is locked` is exactly
    what this raises, which is why matching prose looks like it covers the case and does not.
    """
    conflict = _snapshot_conflict(tmp_path / "snapshot")

    assert conflict.orig is not None
    assert conflict.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
    assert server_mod._is_locked(conflict) is True


def test_a_non_contention_store_error_is_not_retryable(tmp_path: Path) -> None:
    """The control for widening the predicate: a fault no retry can fix must still escape.

    A schema fault is the honest example — it arrives as `OperationalError`, so it is the class
    `_write` actually inspects, and answering it 503 would tell the owner to try again forever.
    """
    eng = get_engine(tmp_path / "broken")
    ensure_schema(eng)
    with pytest.raises(OperationalError) as caught:
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO no_such_table (k) VALUES ('x')"))

    assert caught.value.orig is not None
    assert caught.value.orig.sqlite_errorcode == sqlite3.SQLITE_ERROR
    assert server_mod._is_locked(caught.value) is False


def test_a_write_takes_the_write_lock_at_begin_so_no_commit_can_invalidate_its_read(
    live: Live, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skip is a read-modify-write, and the web write path routes it the way T134 routed every
    other one: `write_connection`, IMMEDIATE at BEGIN (F6). Under the old DEFERRED `engine.begin()`
    a run committing between the route's read and its write raised `SQLITE_BUSY_SNAPSHOT` (517),
    which `busy_timeout` never waits on; the whole transaction was retried and, against a run
    committing per board, could exhaust its three attempts and answer 503.

    The same injection as before — a second connection tries to commit on the route's own read —
    now has to wait for the route's lock and is REFUSED, and the route writes on its first attempt
    with nothing classified as contention. Against the DEFERRED path the lane commit lands and the
    route meets 517, so both assertions below fail there.
    """
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")

    db_path = tmp_path / "data" / DB_FILENAME
    lane_outcome: list[str] = []
    real_get_engine = server_mod.get_engine

    def spy_get_engine(data_dir: Path, busy_timeout_ms: int = 5000) -> Engine:
        eng = real_get_engine(data_dir, busy_timeout_ms=busy_timeout_ms)

        @event.listens_for(eng, "after_cursor_execute")
        def _commit_underneath_the_read(
            conn: Any, cursor: Any, statement: str, *_rest: Any
        ) -> None:
            # Matched on `postings`: the route's read is `SELECT postings.job_id ...`.
            if lane_outcome or "postings" not in statement:
                return
            lane = sqlite3.connect(str(db_path), timeout=0.05)
            try:
                lane.execute("INSERT INTO app_state (key, value) VALUES ('t132-lane', 'x')")
                lane.commit()
                lane_outcome.append("committed")
            except sqlite3.OperationalError:
                lane_outcome.append("refused")
            finally:
                lane.close()

        return eng

    monkeypatch.setattr(server_mod, "get_engine", spy_get_engine)

    classified: list[int | None] = []
    real_is_locked = server_mod._is_locked

    def spy_is_locked(exc: OperationalError) -> bool:
        classified.append(getattr(exc.orig, "sqlite_errorcode", None))
        return real_is_locked(exc)

    monkeypatch.setattr(server_mod, "_is_locked", spy_is_locked)

    answered = call(live, f"/api/queue/{posting_id}/skipped", method="POST", bearer=live.token)

    assert lane_outcome == ["refused"], "the write lock was not held from BEGIN"
    assert classified == [], "the write met contention it should have excluded at BEGIN"
    assert answered.status == 200
    assert answered.json() == {"outcome": "skipped"}
    # Counted through the store, not through the response that claimed it.
    with engine.connect() as conn:
        assert set(skipped_job_ids(conn)) == {job_id}


def test_a_batch_skip_reads_the_standing_set_before_it_takes_the_write_lock(
    live: Live, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch route's standing set is `delivered_unapplied` — 2.2-2.8 s on the live store — and
    it used to be read INSIDE the write transaction (F6). DEFERRED, a run committing during that
    read failed every attempt with 517 and the owner's click answered 503; IMMEDIATE with the read
    still inside, the run's writers would be locked out for the whole read instead. The set is a
    filter, not an invariant, so it is read on its own connection first.

    A second connection commits during EVERY standing read, as a run committing per board does.
    Both halves are asserted: the run was never locked out, and the batch still wrote.
    """
    with engine.begin() as conn:
        _one, job_one = _deliver(conn, "one")
        _two, job_two = _deliver(conn, "two")

    db_path = tmp_path / "data" / DB_FILENAME
    lane_outcome: list[str] = []
    real_standing = server_mod.delivered_unapplied

    def standing_while_a_run_commits(conn: Connection, **kw: Any) -> Any:
        rows = real_standing(conn, **kw)
        lane = sqlite3.connect(str(db_path), timeout=0.05)
        try:
            lane.execute(
                "INSERT INTO app_state (key, value) VALUES (?, 'x')",
                (f"run-{len(lane_outcome)}",),
            )
            lane.commit()
            lane_outcome.append("committed")
        except sqlite3.OperationalError:
            lane_outcome.append("refused")
        finally:
            lane.close()
        return rows

    monkeypatch.setattr(server_mod, "delivered_unapplied", standing_while_a_run_commits)

    answer = call(
        live,
        "/api/queue/skip",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, job_two]},
    )

    assert answer.status == 200, answer.body[:200]
    assert answer.json() == {"skipped": [job_one, job_two], "failed": [], "already": []}
    assert lane_outcome == ["committed"], lane_outcome
    with engine.connect() as conn:
        assert set(skipped_job_ids(conn)) == {job_one, job_two}


def test_marking_applied_twice_appends_exactly_one_event(live: Live, engine: Engine) -> None:
    """An endpoint a browser can re-POST must be idempotent in the LOG as well as in the state.
    An immutable event log is only readable if every row in it records something that happened,
    and a refresh is not an event."""
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "one")
    assert _event_count(engine) == 0

    first = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert first.status == 200
    assert first.json() == {"outcome": "created", "job_id": job}
    # The control for the count assertion below: the FIRST write really does append an event, so
    # "no new event" is a measurement rather than a log nothing ever writes to.
    after_first = _event_count(engine)
    assert after_first == 1

    second = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert second.status == 200
    assert second.json() == {"outcome": "unchanged", "job_id": job}
    assert _event_count(engine) == after_first

    with engine.connect() as conn:
        statuses = conn.execute(select(applications.c.status)).scalars().all()
    assert list(statuses) == ["applied"]


def test_unapplied_returns_the_lead_to_the_queue_and_keeps_the_applied_event(
    live: Live, engine: Engine
) -> None:
    """The undo the frontend's toast needs. Without it the row comes back on screen while the
    store still says `applied` forever, and the lead never re-enters the queue.

    The applied event is NOT deleted: the record has to read "applied, then withdrawn", which is
    what happened. Erasing it would be a tidier log and a false one.
    """
    with engine.begin() as conn:
        posting_id, job = _deliver(conn, "one")

    assert [
        row["posting_id"] for row in call(live, "/api/queue", bearer=live.token).json()["rows"]
    ] == [posting_id]

    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert call(live, "/api/queue", bearer=live.token).json()["rows"] == []

    undo = call(live, f"/api/queue/{posting_id}/unapplied", method="POST", bearer=live.token)
    assert undo.status == 200
    assert undo.json() == {"outcome": "transitioned", "job_id": job}

    restored = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in restored["rows"]] == [posting_id]
    assert restored["counts"]["applied_ever"] == 0

    with engine.connect() as conn:
        events = conn.execute(
            select(application_events.c.event_type, application_events.c.to_status).order_by(
                application_events.c.id
            )
        ).all()
        rows = conn.execute(select(applications.c.status, applications.c.submitted_at)).all()
    assert [(event.event_type, event.to_status) for event in events] == [
        ("created", "applied"),
        ("status_change", "withdrawn"),
    ]
    assert [row.status for row in rows] == ["withdrawn"]
    # `submitted_at` stands: an application that really was submitted must not read as one that
    # never was.
    assert rows[0].submitted_at is not None

    # Idempotent in the log, exactly like `applied`: a second undo records nothing.
    before = _event_count(engine)
    again = call(live, f"/api/queue/{posting_id}/unapplied", method="POST", bearer=live.token)
    assert again.json()["outcome"] == "unchanged"
    assert _event_count(engine) == before


def test_skip_removes_a_lead_and_unskip_restores_it(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    skipped = call(live, f"/api/queue/{posting_id}/skipped", method="POST", bearer=live.token)
    assert skipped.json() == {"outcome": "skipped"}
    gone = call(live, "/api/queue", bearer=live.token).json()
    assert gone["rows"] == []
    assert gone["counts"]["skipped"] == 1
    # A skip is NOT an application: it must never inflate the conversion count.
    assert gone["counts"]["applied_ever"] == 0

    unskipped = call(live, f"/api/queue/{posting_id}/unskip", method="POST", bearer=live.token)
    assert unskipped.json() == {"outcome": "unskipped"}
    back = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in back["rows"]] == [posting_id]
    assert back["counts"]["skipped"] == 0


def test_the_reconcile_after_a_skip_reads_the_store_only_once_it_holds_the_queue_lock(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """`_reconcile` is a single pass and stays one (T135), which is safe only while its snapshot
    is taken inside the lock: a SELECT before the lock would pin a snapshot another holder's
    commit could make stale. Every statement on the read-only engine is recorded against the lock
    acquisition, and the folder landing in `_skipped/` proves the pass really ran."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)
    assert len(standing) == 1, "no folder, so the move below is unfalsifiable"
    order: list[str] = []
    real_engine, real_lock = server_mod.get_readonly_engine, queue_mod._queue_lock

    def recording_engine(data_dir: Path, busy_timeout_ms: int = 5000) -> Engine:
        made = real_engine(data_dir, busy_timeout_ms=busy_timeout_ms)
        event.listen(made, "before_cursor_execute", lambda *_args: order.append("sql"))
        return made

    @contextmanager
    def recording_lock(root: Path) -> Iterator[Path]:
        with real_lock(root) as path:
            order.append("lock")
            yield path

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(server_mod, "get_readonly_engine", recording_engine)
        mp.setattr(queue_mod, "_queue_lock", recording_lock)
        answered = call(live, f"/api/queue/{posting_id}/skipped", method="POST", bearer=live.token)

    assert answered.json() == {"outcome": "skipped"}
    assert _queue_folders(ctx.queue_root / SKIPPED_DIR) == standing
    assert order[0] == "lock" and "sql" in order, order


def test_a_batch_skip_is_one_write_that_drains_what_it_can_and_names_what_it_could_not(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """The bulk-skip contract, all of it: 200 for a batch that is only partly skippable, the two
    standing jobs in `skipped`, the id that is in no lane in `failed`, and BOTH folders under
    `_skipped/` — counted through the filesystem rather than through the response that claimed it.

    The unskippable id is checked in the same test as the skippable ones on this module's standing
    rule: a route that answered `failed` for everything would pass a refusal test on its own.
    """
    with engine.begin() as conn:
        one, job_one = _deliver(conn, "one")
        two, job_two = _deliver(conn, "two")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)
    assert len(standing) == 2, "two folders have to exist or the move below is unfalsifiable"

    answer = call(
        live,
        "/api/queue/skip",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, 999999, job_two]},
    )

    assert answer.status == 200, answer.body[:200]
    # Request order is preserved in both lists, so a client can pair an id with its outcome.
    assert answer.json() == {"skipped": [job_one, job_two], "failed": [999999], "already": []}
    # The FOLDERS, not the response: the drain is the deliverable and the response is the claim.
    assert _queue_folders(ctx.queue_root) == []
    assert _queue_folders(ctx.queue_root / SKIPPED_DIR) == standing

    page = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in page["rows"] if row["posting_id"] in (one, two)] == []
    assert page["counts"]["skipped"] == 2
    # A skip is not an application, in a batch exactly as it is one at a time.
    assert page["counts"]["applied_ever"] == 0


def test_a_batch_unskip_returns_every_id_it_was_given_to_the_queue(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """The undo half. One call, so the toast's Undo is one write and not N."""
    with engine.begin() as conn:
        one, job_one = _deliver(conn, "one")
        two, job_two = _deliver(conn, "two")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)

    call(
        live,
        "/api/queue/skip",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, job_two]},
    )
    undone = call(
        live,
        "/api/queue/unskip",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, job_two]},
    )

    assert undone.status == 200, undone.body[:200]
    assert undone.json() == {"skipped": [job_one, job_two], "failed": [], "already": []}
    assert _queue_folders(ctx.queue_root) == standing
    assert _queue_folders(ctx.queue_root / SKIPPED_DIR) == []
    page = call(live, "/api/queue", bearer=live.token).json()
    assert sorted(row["posting_id"] for row in page["rows"]) == sorted([one, two])
    assert page["counts"]["skipped"] == 0


def test_a_batch_skip_obeys_the_same_bearer_and_host_checks_as_every_other_route(
    live: Live, engine: Engine
) -> None:
    """The checks live in the dispatcher, so this asserts the batch route did not arrive with its
    own. Each refusal carries the request that SUCCEEDS, this module's standing rule."""
    with engine.begin() as conn:
        _one, job_one = _deliver(conn, "one")
    payload = {"job_ids": [job_one]}

    assert call(live, "/api/queue/skip", method="POST", bearer=None, body=payload).status == 401
    assert (
        call(
            live,
            "/api/queue/skip",
            method="POST",
            bearer=live.token,
            host="evil.test",
            body=payload,
        ).status
        == 403
    )
    assert (
        call(live, "/api/queue/skip", method="POST", bearer=live.token, body=payload).status == 200
    )


def test_a_batch_skip_refuses_a_body_that_is_not_a_list_of_job_ids(
    live: Live, engine: Engine
) -> None:
    """A malformed batch is a 400 and writes nothing — never a 500, and never a partial skip from
    a body the route could not read. `true` is rejected with the integers because Python reads a
    bool as an `int`, so a bare `isinstance` check would skip job 1."""
    with engine.begin() as conn:
        _one, job_one = _deliver(conn, "one")

    for body in ([job_one], {"job_ids": job_one}, {"job_ids": ["1"]}, {"job_ids": [True]}, {}):
        answer = call(live, "/api/queue/skip", method="POST", bearer=live.token, body=body)
        assert answer.status == 400, (body, answer.status, answer.body[:200])
    assert call(live, "/api/queue", bearer=live.token).json()["counts"]["skipped"] == 0

    assert (
        call(
            live,
            "/api/queue/skip",
            method="POST",
            bearer=live.token,
            body={"job_ids": [job_one]},
        ).status
        == 200
    )


def test_report_removes_a_lead_and_unreport_restores_it(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    reported = call(live, f"/api/queue/{posting_id}/reported", method="POST", bearer=live.token)
    assert reported.json() == {"outcome": "reported"}
    gone = call(live, "/api/queue", bearer=live.token).json()
    assert gone["rows"] == []
    assert gone["counts"]["reported"] == 1
    # A report is neither an application nor a skip: it must inflate neither of those counts.
    assert gone["counts"]["applied_ever"] == 0
    assert gone["counts"]["skipped"] == 0

    undone = call(live, f"/api/queue/{posting_id}/unreport", method="POST", bearer=live.token)
    assert undone.json() == {"outcome": "unreported"}
    back = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in back["rows"]] == [posting_id]
    assert back["counts"]["reported"] == 0


def test_a_batch_manual_move_lists_the_leads_apart_and_one_call_undoes_it(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """The apply-by-hand contract end to end: one call moves a selection out of Jobs to explore
    into the `manual` list and `_manual/` on disk, an id in no lane is named in `failed`, it is
    neither a skip nor an application, and one `unmanual` call puts every lead back."""
    with engine.begin() as conn:
        one, job_one = _deliver(conn, "one")
        two, job_two = _deliver(conn, "two")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)
    assert len(standing) == 2, "two folders have to exist or the move below is unfalsifiable"

    moved = call(
        live,
        "/api/queue/manual",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, 999999, job_two]},
    )
    assert moved.status == 200, moved.body[:200]
    assert moved.json() == {"manual": [job_one, job_two], "failed": [999999], "already": []}
    assert _queue_folders(ctx.queue_root) == []
    assert _queue_folders(ctx.queue_root / MANUAL_DIR) == standing
    page = call(live, "/api/queue", bearer=live.token).json()
    assert page["rows"] == [] and page["review"] == []
    assert sorted(row["posting_id"] for row in page["manual"]) == sorted([one, two])
    assert page["counts"]["manual"] == 2
    assert (page["counts"]["skipped"], page["counts"]["applied_ever"]) == (0, 0)

    undone = call(
        live,
        "/api/queue/unmanual",
        method="POST",
        bearer=live.token,
        body={"job_ids": [job_one, job_two]},
    )
    assert undone.json() == {"manual": [job_one, job_two], "failed": [], "already": []}
    assert _queue_folders(ctx.queue_root) == standing
    assert _queue_folders(ctx.queue_root / MANUAL_DIR) == []
    back = call(live, "/api/queue", bearer=live.token).json()
    assert sorted(row["posting_id"] for row in back["rows"]) == sorted([one, two])
    assert (back["manual"], back["counts"]["manual"]) == ([], 0)


def test_a_single_manual_move_and_its_undo(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    moved = call(live, f"/api/queue/{posting_id}/manual", method="POST", bearer=live.token)
    assert moved.json() == {"outcome": "manual"}
    page = call(live, "/api/queue", bearer=live.token).json()
    assert page["rows"] == []
    assert [row["posting_id"] for row in page["manual"]] == [posting_id]

    undone = call(live, f"/api/queue/{posting_id}/unmanual", method="POST", bearer=live.token)
    assert undone.json() == {"outcome": "unmanual"}
    back = call(live, "/api/queue", bearer=live.token).json()
    assert [row["posting_id"] for row in back["rows"]] == [posting_id]
    assert back["manual"] == []


def test_reporting_a_posting_that_does_not_exist_is_a_404(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    assert call(live, "/api/queue/999999/reported", method="POST", bearer=live.token).status == 404
    assert (
        call(live, f"/api/queue/{posting_id}/reported", method="POST", bearer=live.token).status
        == 200
    )


def test_marking_a_posting_that_does_not_exist_is_a_404(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    assert call(live, "/api/queue/999999/applied", method="POST", bearer=live.token).status == 404
    assert (
        call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token).status
        == 200
    )


def test_the_applied_history_names_a_closed_lead_and_one_that_never_reached_the_queue(
    live: Live, engine: Engine
) -> None:
    """`GET /api/applied`, the third page's whole payload.

    Two applications, chosen because they are the two shapes the live store actually holds: one
    the queue delivered and the owner marked, whose posting the employer has since taken down,
    and one imported from another tool's history, whose job never reached the delivery queue at
    all. The second is what `posting_id: null` is FOR — the page has to say what was applied to
    without claiming a delivery that never happened, and a row that invented a posting id would
    hand the PDF and unmark controls an id the queue never offered.

    `posting_closed` counts the first and not the second, which is what makes it answerable at a
    recruiter call: applied, and the requisition is gone.
    """
    with engine.begin() as conn:
        closed_posting, _closed_job = _deliver(conn, "one", pdf_uri=None)
        conn.execute(
            update(postings)
            .where(postings.c.id == closed_posting)
            .values(status="closed", closed_at=NOW)
        )
        never_queued = _undelivered(conn, "two")
        create_application(
            conn,
            job_id=never_queued,
            status="applied",
            source="import",
            occurred_at=NOW - timedelta(days=5),
        )

    # Through the route the queue page uses, so the mark under test is the one it writes.
    marked = call(live, f"/api/queue/{closed_posting}/applied", method="POST", bearer=live.token)
    assert marked.status == 200

    response = call(live, "/api/applied", bearer=live.token)
    assert response.status == 200
    payload = response.json()
    # Newest first, and the imported row was applied to five days earlier.
    assert [row["posting_id"] for row in payload["rows"]] == [closed_posting, None]
    lead, imported = payload["rows"]

    assert lead["company"] == "Acme one"
    assert lead["title"] == "Software Engineer"
    assert lead["status"] == "applied"
    assert lead["posting_status"] == "closed"
    assert lead["closed_at"] == "2026-08-26T12:00:00+00:00"
    assert lead["source"] == "web"
    # No PDF was ever built for this lead, so the control the page offers must not claim one.
    assert lead["pdf_available"] is False
    assert lead["pdf_uri"] is None

    assert imported["company"] == "Acme two"
    assert imported["title"] == "Data Engineer"
    assert imported["location"] == "Austin, TX"
    assert imported["apply_url"] == "https://careers.acme.test/apply"
    assert imported["posting_status"] == "open"
    assert imported["closed_at"] is None
    assert imported["source"] == "import"
    # An explicit offset, never a naive timestamp: the store holds naive UTC and a browser reads
    # a bare timestamp as LOCAL time (D-485 finding 1).
    assert imported["submitted_at"] == "2026-08-21T12:00:00+00:00"

    counts = payload["counts"]
    assert counts["total"] == 2
    # The whole closed catalog every time, so a 0 here is a measurement rather than an absence.
    assert counts["by_status"] == {
        "interested": 0,
        "applied": 2,
        "interviewing": 0,
        "offer": 0,
        "rejected": 0,
        "withdrawn": 0,
    }
    assert counts["posting_closed"] == 1


def test_an_applied_row_names_the_provider_that_discovered_its_posting(
    live: Live, engine: Engine
) -> None:
    """T297: the pace split by discovery source reads `provider` off each row.

    Both shapes the page holds, with providers that differ from the default and from each other:
    a delivered lead (resolved through `_delivered_select`) and an imported application whose job
    never reached the queue (resolved through `_job_posting_select`). A provider only the first
    path carried would leave every imported application in the "not recorded" bucket.
    """
    with engine.begin() as conn:
        _posting, delivered_job = _deliver(conn, "lev", provider="lever")
        create_application(
            conn,
            job_id=delivered_job,
            status="applied",
            source="import",
            occurred_at=NOW - timedelta(days=1),
        )
        imported_job = _undelivered(conn, "ash")
        conn.execute(
            update(companies).where(companies.c.slug == "acme-ash").values(provider="ashby")
        )
        create_application(
            conn,
            job_id=imported_job,
            status="applied",
            source="import",
            occurred_at=NOW - timedelta(days=2),
        )

    rows = call(live, "/api/applied", bearer=live.token).json()["rows"]
    assert {row["company"]: row["provider"] for row in rows} == {
        "Acme lev": "lever",
        "Acme ash": "ashby",
    }


def test_the_applied_row_describes_the_posting_the_application_was_made_against(
    live: Live, engine: Engine
) -> None:
    """`applications.posting_version_id` decides the row's posting, not `_supersedes`.

    The eBay shape `_supersedes` exists for: one job holding two delivered postings, an open
    requisition and a dead copy. `_delivered_winners` prefers the LIVE one (D-432), which is right
    for the queue — it is looking for work — and wrong here, because the owner applied against the
    copy that is now closed. Without this the page answers `posting_status: "open"`,
    `closed_at: null` and serves the résumé tailored for a requisition nobody applied to.

    `_deliver` mints a company per delivery, so the two postings here sit on sibling company rows;
    every assertion below is keyed on the posting id and its standing rather than on the name.
    """
    with engine.begin() as conn:
        live_posting, job = _deliver(conn, "live", pdf_uri="file:///out/live.pdf")
        dead_posting, _same = _deliver(
            conn,
            "dead",
            job_id=job,
            pdf_uri="file:///out/dead.pdf",
            delivered_at=NOW + timedelta(hours=1),
        )
        conn.execute(
            update(postings)
            .where(postings.c.id == dead_posting)
            .values(status="closed", closed_at=NOW)
        )
        applied_against = int(
            conn.execute(
                select(posting_versions.c.id).where(posting_versions.c.posting_id == dead_posting)
            ).scalar_one()
        )
        create_application(
            conn, job_id=job, posting_version_id=applied_against, status="applied"
        )

    row = call(live, "/api/applied", bearer=live.token).json()["rows"][0]
    assert row["posting_id"] == dead_posting
    assert row["posting_status"] == "closed"
    assert row["closed_at"] == "2026-08-26T12:00:00+00:00"
    # The résumé that went out, which is the one tailored for the requisition applied to.
    assert row["pdf_uri"] == "file:///out/dead.pdf"
    # The live sibling is still there and is still what the QUEUE would offer — this changed the
    # applied page's reading of one application, not the delivery rule.
    assert live_posting != dead_posting


def test_an_unresolvable_applied_version_keeps_the_delivery_queues_own_choice(
    live: Live, engine: Engine
) -> None:
    """The fallback, asserted so the branch above cannot be the only path that works.

    Two applications that name no usable version: one with `posting_version_id` NULL — every row
    `mark_job_applied` wrote before A4, and every row whose posting had no version — and one
    naming a version on a posting the queue never DELIVERED, which has no artifact and therefore
    no résumé or delivered id to offer. Both keep `_supersedes`' live winner.
    """
    with engine.begin() as conn:
        live_posting, job = _deliver(conn, "live", pdf_uri="file:///out/live.pdf")
        dead_posting, _same = _deliver(
            conn, "dead", job_id=job, delivered_at=NOW + timedelta(hours=1)
        )
        conn.execute(
            update(postings)
            .where(postings.c.id == dead_posting)
            .values(status="closed", closed_at=NOW)
        )
        create_application(conn, job_id=job, status="applied")

        undelivered_job = _undelivered(conn, "two")
        undelivered_version = int(
            conn.execute(
                insert(posting_versions).values(
                    posting_id=int(
                        conn.execute(
                            select(postings.c.id).where(postings.c.job_id == undelivered_job)
                        ).scalar_one()
                    ),
                    content_hash="v-two",
                    body_text=JD_ELIGIBLE,
                    captured_at=NOW,
                    capture_reason="new",
                )
            ).inserted_primary_key[0]
        )
        create_application(
            conn,
            job_id=undelivered_job,
            posting_version_id=undelivered_version,
            status="applied",
            occurred_at=NOW - timedelta(days=5),
        )

    rows = call(live, "/api/applied", bearer=live.token).json()["rows"]
    unnamed, never_delivered = rows
    assert unnamed["posting_id"] == live_posting
    assert unnamed["posting_status"] == "open"
    assert unnamed["pdf_uri"] == "file:///out/live.pdf"
    # Never delivered, so no posting id and no résumé — the posting's own facts still answer
    # "what was applied to".
    assert never_delivered["posting_id"] is None
    assert never_delivered["title"] == "Data Engineer"
    assert never_delivered["pdf_uri"] is None


def test_only_a_jobs_latest_submitted_attempt_offers_the_unmark(
    live: Live, engine: Engine
) -> None:
    """`can_unmark` per ROW, because the write behind it is per JOB.

    `mark_job_unapplied` resolves posting -> job -> `attempts[-1]`, so a control offered on an
    earlier attempt makes a promise about a row the reader did not click. Both orders are seeded
    here because they fail differently: with the submitted attempt FIRST the click answers
    `unchanged` and nothing happens, and with it SECOND the click withdraws an attempt further
    down the page.
    """
    with engine.begin() as conn:
        first_posting, first_job = _deliver(conn, "one")
        second_posting, second_job = _deliver(conn, "two")
        # Submitted attempt, then a `track add --new-attempt` row sitting at `interested`.
        early_applied = create_application(
            conn, job_id=first_job, status="applied", occurred_at=NOW - timedelta(days=5)
        )
        later_interested = create_application(conn, job_id=first_job, status="interested")
        # The inverted order: a dead earlier attempt under a live one.
        early_rejected = create_application(
            conn, job_id=second_job, status="rejected", occurred_at=NOW - timedelta(days=5)
        )
        later_applied = create_application(
            conn, job_id=second_job, status="applied", occurred_at=NOW - timedelta(days=1)
        )

    payload = call(live, "/api/applied", bearer=live.token).json()
    offered = {row["application_id"]: row["can_unmark"] for row in payload["rows"]}

    # Neither row on the first job: the latest attempt does not read as submitted, so there is
    # nothing to withdraw, and the earlier one is not the row the write would reach.
    assert offered[early_applied] is False
    assert offered[later_interested] is False
    # And on the second job exactly the row the write acts on, and only that row.
    assert offered[early_rejected] is False
    assert offered[later_applied] is True
    # The ids the page would key the control on are the delivered postings, not a sibling's.
    postings_by_application = {row["application_id"]: row["posting_id"] for row in payload["rows"]}
    assert postings_by_application[later_applied] == second_posting
    assert postings_by_application[later_interested] == first_posting


def test_an_undelivered_application_never_offers_the_unmark(live: Live, engine: Engine) -> None:
    """No posting id, so no control: every existing write route keys on one."""
    with engine.begin() as conn:
        never_queued = _undelivered(conn, "two")
        create_application(conn, job_id=never_queued, status="applied")

    row = call(live, "/api/applied", bearer=live.token).json()["rows"][0]
    assert row["posting_id"] is None
    assert row["can_unmark"] is False


def test_an_undelivered_applications_follow_up_is_written_on_the_job_route(
    live: Live, engine: Engine
) -> None:
    """The gap D-517 left open: 58 of the owner's 61 applications were IMPORTED, so they carry no
    posting the queue delivered — and every follow-up write route keyed on one. The store was
    always job-keyed (`queue.followup.<job_id>`), so the read side already showed these rows; only
    the write was unreachable, which left the date input on 3 rows out of 61.

    Keyed on `job_id` and mounted under `/api/applied` rather than `/api/queue`, because that is
    the surface it serves and the id it takes is not a posting id.
    """
    with engine.begin() as conn:
        never_queued = _undelivered(conn, "two")
        create_application(conn, job_id=never_queued, status="applied")
    today = local_today()
    due = (today - timedelta(days=2)).isoformat()

    written = call(
        live,
        f"/api/applied/{never_queued}/followup",
        method="POST",
        bearer=live.token,
        body={"date": due},
    )
    assert written.status == 200, written.body[:200]
    assert written.json()["follow_up"] == due

    payload = call(live, "/api/applied", bearer=live.token).json()
    assert [row["follow_up"] for row in payload["rows"]] == [due]
    assert payload["counts"]["follow_up_due"] == 1
    with engine.begin() as conn:
        assert followup_job_dates(conn) == {never_queued: due}

    cleared = call(
        live, f"/api/applied/{never_queued}/unfollowup", method="POST", bearer=live.token
    )
    assert cleared.status == 200
    assert cleared.json()["follow_up"] is None
    gone = call(live, "/api/applied", bearer=live.token).json()
    assert [row["follow_up"] for row in gone["rows"]] == [None]
    with engine.begin() as conn:
        assert followup_job_dates(conn) == {}


def test_the_job_route_refuses_a_job_that_holds_no_application(
    live: Live, engine: Engine
) -> None:
    """The guard that keeps this from being a second way to write ANY job's date: the route takes
    a job id off the wire, so without it a typo — or a walk of the integers — would mint state for
    a job nothing was ever applied to, on a page that would then not show the row it wrote.
    """
    with engine.begin() as conn:
        _posting_id, job_id = _deliver(conn, "one")

    refused = call(
        live,
        f"/api/applied/{job_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": local_today().isoformat()},
    )
    assert refused.status == 404, refused.body[:200]
    with engine.begin() as conn:
        assert followup_job_dates(conn) == {}


def test_the_job_route_parses_a_date_as_strictly_as_the_queue_route(
    live: Live, engine: Engine
) -> None:
    """One parser for both routes, asserted rather than assumed: an instant is not a day, and the
    ±366-day bound is the same bound. A second handler with its own parse is how two surfaces
    drift into accepting different values for one stored key.
    """
    with engine.begin() as conn:
        never_queued = _undelivered(conn, "three")
        create_application(conn, job_id=never_queued, status="applied")

    instant = call(
        live,
        f"/api/applied/{never_queued}/followup",
        method="POST",
        bearer=live.token,
        body={"date": "2026-09-20T09:00"},
    )
    assert instant.status == 400
    assert instant.json()["error"] == FOLLOWUP_DATE_REASON

    far = call(
        live,
        f"/api/applied/{never_queued}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (local_today() + timedelta(days=400)).isoformat()},
    )
    assert far.status == 400
    assert far.json()["error"] == FOLLOWUP_RANGE_REASON
    with engine.begin() as conn:
        assert followup_job_dates(conn) == {}


def test_an_applied_leads_follow_up_reaches_the_applied_history_and_its_band(
    live: Live, engine: Engine
) -> None:
    """The gap T83 left: a follow-up SURVIVES `mark_job_applied` in the store, but `queue_payload`
    is built on `delivered_unapplied`, so an applied lead was in neither lane and no surface
    showed its date or let the owner set one — and the applied lead is exactly the one the owner
    follows up on.

    The count is per JOB, not per attempt: two attempts on one job carry the same date (the key is
    `queue.followup.<job_id>`), and counting both would report two pieces of work where there is
    one. `<=` today, so a date that slipped past unread is counted.
    """
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
        # Two attempts, both reading as submitted, so the dedup is exercised rather than asserted
        # on a shape that cannot distinguish the two rules.
        create_application(
            conn, job_id=job_id, status="applied", occurred_at=NOW - timedelta(days=5)
        )
        create_application(conn, job_id=job_id, status="interviewing")
    today = local_today()
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)

    overdue = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today - timedelta(days=3)).isoformat()},
    )
    assert overdue.status == 200, overdue.body[:200]

    payload = call(live, "/api/applied", bearer=live.token).json()
    # Resolved on `job_id`, so every attempt on the job carries it — the store holds one date.
    assert [row["follow_up"] for row in payload["rows"]] == [
        (today - timedelta(days=3)).isoformat()
    ] * 2
    assert payload["counts"]["follow_up_due"] == 1

    # Tomorrow's date is pinned but not due, and the same two rows now count for nothing.
    later = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today + timedelta(days=1)).isoformat()},
    )
    assert later.status == 200, later.body[:200]
    future = call(live, "/api/applied", bearer=live.token).json()
    assert [row["follow_up"] for row in future["rows"]] == [
        (today + timedelta(days=1)).isoformat()
    ] * 2
    assert future["counts"]["follow_up_due"] == 0

    cleared = call(
        live, f"/api/queue/{posting_id}/unfollowup", method="POST", bearer=live.token
    )
    assert cleared.status == 200
    gone = call(live, "/api/applied", bearer=live.token).json()
    assert [row["follow_up"] for row in gone["rows"]] == [None, None]
    assert gone["counts"]["follow_up_due"] == 0


def test_a_withdrawn_attempts_follow_up_is_not_counted_as_due(
    live: Live, engine: Engine
) -> None:
    """`follow_up_due` is gated on `APPLIED_STATUSES`, exactly as `posting_closed` is: a withdrawn
    attempt is not an application anybody is waiting on, so its date is shown and not counted."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
        create_application(conn, job_id=job_id, status="withdrawn")
    today = local_today()
    call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": today.isoformat()},
    )

    payload = call(live, "/api/applied", bearer=live.token).json()
    # Shown on the row — the date is still pinned to the lead, which is the queue's business.
    assert payload["rows"][0]["follow_up"] == today.isoformat()
    assert payload["counts"]["follow_up_due"] == 0


def test_the_applied_history_is_read_only_and_needs_the_token(live: Live, engine: Engine) -> None:
    """A read, through `_read`, like `/api/queue`: no token is a 401 and a POST is not a route.

    The paired 200 is in the same test on purpose — a server that answered 401 or 404 to
    everything would pass both refusals on its own.
    """
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)

    assert call(live, "/api/applied", bearer=None).status == 401
    assert call(live, "/api/applied", method="POST", bearer=live.token).status == 404
    served = call(live, "/api/applied", bearer=live.token)
    assert served.status == 200
    assert len(served.json()["rows"]) == 1


# ------------------------------------------------------------------------------ viewer staleness


def test_the_code_fingerprint_moves_when_a_source_file_changes_and_only_then(
    tmp_path: Path,
) -> None:
    """Size and mtime of every `.py` under the package: a merge under an editable install rewrites
    files, and that is the change a running viewer cannot otherwise see in itself."""
    package = tmp_path / "pkg"
    (package / "sub").mkdir(parents=True)
    module = package / "sub" / "mod.py"
    module.write_text("x = 1\n")
    (package / "notes.txt").write_text("not python")
    before = server_mod.code_fingerprint(package)
    assert server_mod.code_fingerprint(package) == before

    (package / "notes.txt").write_text("still not python, now longer")
    assert server_mod.code_fingerprint(package) == before

    stat = module.stat()
    os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    touched = server_mod.code_fingerprint(package)
    assert touched != before

    (package / "new.py").write_text("")
    assert server_mod.code_fingerprint(package) != touched


def test_the_version_route_names_the_bundle_on_disk_and_reports_a_code_change(
    live: Live, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page compares `bundle` with the script it loaded, and `code_changed` says the Python on
    disk is no longer the Python this process imported."""
    index = (server_mod.static_root() / "index.html").read_text(encoding="utf-8")
    response = call(live, "/api/version", bearer=live.token)
    assert response.status == 200
    payload = response.json()
    assert payload["code_changed"] is False
    assert f'src="/assets/{payload["bundle"]}"' in index

    monkeypatch.setattr(server_mod, "code_fingerprint", lambda package=None: "moved")
    assert call(live, "/api/version", bearer=live.token).json()["code_changed"] is True
    assert call(live, "/api/version", bearer=None).status == 401


def test_a_held_port_is_recognised_as_this_owners_viewer_of_this_store_and_nothing_else_is(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """`boardwatch web` on a port its own viewer holds reuses it instead of failing to bind. The
    probe says yes only for a listener that PROVES it holds the token and serves the same store,
    and never sends the token itself."""
    host, port = live.authority.split(":")
    assert server_mod.viewer_answers(host, int(port), live.token, ctx) is True
    assert server_mod.viewer_answers(host, int(port), "not-the-token", ctx) is False
    elsewhere = replace(ctx, queue_root=ctx.queue_root / "elsewhere")
    assert server_mod.viewer_answers(host, int(port), live.token, elsewhere) is False


def test_the_probe_never_sends_the_token_and_survives_a_listener_that_is_not_http(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """Loopback is reachable from every local account, so whatever holds the port may not be the
    owner's. A raw listener records what the probe sends — no token in it — and answers with a
    non-HTTP greeting, which must read as "not a viewer" rather than escape as an exception."""
    received: list[bytes] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve() -> None:
        client, _ = listener.accept()
        with client:
            received.append(client.recv(65536))
            client.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert server_mod.viewer_answers("127.0.0.1", port, live.token, ctx) is False
    finally:
        thread.join(timeout=5)
        listener.close()
    assert received, "the probe sent nothing, so the token check below is vacuous"
    assert live.token.encode() not in received[0]
    assert b"Authorization" not in received[0]

    # Nothing listening at all: the port just released.
    assert server_mod.viewer_answers("127.0.0.1", port, live.token, ctx) is False



def _hostile_listener(reply: bytes, *, endless: bool = False) -> tuple[int, Callable[[], None]]:
    """A raw listener on a free port that answers one connection with `reply` — and, `endless`,
    keeps streaming after it until the client goes away. Returns the port and a stopper."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        with client:
            client.recv(65536)
            try:
                client.sendall(reply)
                while endless:
                    client.sendall(b"x" * 65536)
            except OSError:
                return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    def stop() -> None:
        listener.close()
        thread.join(timeout=5)

    return int(listener.getsockname()[1]), stop


@pytest.mark.parametrize(
    ("reply", "endless"),
    [
        # A chunk size the client would accept as negative reads to EOF: refused unread.
        (
            b"HTTP/1.1 200 OK\r\nServer: boardwatch\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n",
            True,
        ),
        # A non-ASCII proof, which `compare_digest` would raise on.
        (
            b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\nConnection: close\r\n\r\n{"proof": "\xc3\xa9"} ',
            False,
        ),
        # Deeply nested, unterminated JSON inside the 4 KiB cap: whatever the decoder raises, a no.
        (
            b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"[" * 4000,
            False,
        ),
    ],
)
def test_a_hostile_listener_reads_as_not_a_viewer_promptly_and_without_raising(
    live: Live, engine: Engine, ctx: ApiContext, reply: bytes, endless: bool
) -> None:
    port, stop = _hostile_listener(reply, endless=endless)
    started = time.monotonic()
    try:
        assert server_mod.viewer_answers("127.0.0.1", port, live.token, ctx) is False
    finally:
        stop()
    assert time.monotonic() - started < 5


def test_the_proof_names_the_database_file_as_the_store_opener_does(ctx: ApiContext) -> None:
    """A literal `~` is not expanded where the store is opened, so `~/data` and `$HOME/data` are
    two stores — and must be two proofs."""
    literal = replace(ctx, settings=ctx.settings.model_copy(update={"data_dir": Path("~/data")}))
    expanded = replace(
        ctx, settings=ctx.settings.model_copy(update={"data_dir": Path.home() / "data"})
    )
    assert server_mod.viewer_proof("t", "a" * 32, "127.0.0.1:1", literal) != server_mod.viewer_proof(
        "t", "a" * 32, "127.0.0.1:1", expanded
    )

def test_the_hello_route_needs_a_well_formed_nonce_and_no_token(live: Live, engine: Engine) -> None:
    good = call(live, f"/api/hello?nonce={'a' * 32}", bearer=None)
    assert good.status == 200
    assert len(good.json()["proof"]) == 64
    assert call(live, "/api/hello?nonce=xyz", bearer=None).status == 400
    assert call(live, "/api/hello", bearer=None).status == 400


# --------------------------------------------------------------------- application lifecycle


def _application_id(engine: Engine, job_id: int) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                select(applications.c.id).where(applications.c.job_id == job_id)
            ).scalar_one()
        )


def _events(engine: Engine) -> list[tuple[str, str | None, str | None, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                application_events.c.event_type,
                application_events.c.to_status,
                application_events.c.note,
                application_events.c.source,
            ).order_by(application_events.c.id)
        ).all()
    return [(row.event_type, row.to_status, row.note, row.source) for row in rows]


def test_outcomes_route_serves_the_stats_outcomes_report(live: Live, engine: Engine) -> None:
    """T398: the page's route and `stats outcomes` share `outcomes_report`."""
    with engine.begin() as conn:
        posting_id, _job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    got = call(live, "/api/outcomes", bearer=live.token)
    assert got.status == 200, got.body[:200]
    report = got.json()
    assert (report["applications"], report["in_flight"], report["resolved"]) == (1, 1, 0)
    assert report["overall"]["responded"] == {"k": 0, "n": 0, "rate": None, "ci": None}
    assert call(live, "/api/outcomes").status == 401


def test_fast_rejections_route_serves_the_stats_list(live: Live, engine: Engine) -> None:
    """T400: a lead marked applied and rejected on the page minutes later is a fast rejection,
    read through the same `fast_rejections_payload` as `stats outcomes --fast-rejections`."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    moved = call(live, f"/api/applications/{application_id}/status", method="POST",
                 bearer=live.token, body={"status": "rejected"})
    assert moved.status == 200, moved.body[:200]
    got = call(live, "/api/fast-rejections", bearer=live.token)
    assert got.status == 200, got.body[:200]
    report = got.json()
    assert report["listed"] == 1
    assert [r["posting_id"] for r in report["rows"]] == [posting_id]
    assert report["wording"] == "possible unstated requirement"
    assert call(live, "/api/fast-rejections").status == 401


def test_the_undo_routes_put_the_same_submission_back(live: Live, engine: Engine) -> None:
    """Group D follow-up 12. `reapplied` is the Undo of `unapplied`, and `"revert": true` the
    status toast's Undo: both keep `submitted_at` and mark their event as a revert, where a plain
    re-mark would re-stamp the date. A `revert` that is not a boolean is refused."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)

    def submitted() -> object:
        with engine.connect() as conn:
            return conn.execute(select(applications.c.submitted_at)).scalar_one()

    first = submitted()
    call(live, f"/api/queue/{posting_id}/unapplied", method="POST", bearer=live.token)
    back = call(live, f"/api/queue/{posting_id}/reapplied", method="POST", bearer=live.token)
    assert back.json() == {"outcome": "transitioned", "job_id": job_id}
    assert submitted() == first
    again = call(live, f"/api/queue/{posting_id}/reapplied", method="POST", bearer=live.token)
    assert again.json()["outcome"] == "unchanged"

    status = f"/api/applications/{application_id}/status"
    call(live, status, method="POST", bearer=live.token, body={"status": "withdrawn"})
    refused = call(live, status, method="POST", bearer=live.token,
                   body={"status": "applied", "revert": "yes"})
    assert refused.status == 400
    undone = call(live, status, method="POST", bearer=live.token,
                  body={"status": "applied", "revert": True})
    assert undone.status == 200, undone.body[:200]
    assert submitted() == first
    with engine.connect() as conn:
        details = conn.execute(
            select(application_events.c.detail_json).order_by(application_events.c.id)
        ).scalars().all()
    assert [d for d in details if d == {"revert": True}] == [{"revert": True}] * 2


def test_a_status_move_appends_one_event_and_a_repeat_appends_none(
    live: Live, engine: Engine
) -> None:
    """`POST /api/applications/<id>/status` is `track status` reached from the page: the same
    writer, the same `status_change` event, with the note on it. The repeat is the browser
    re-POSTing, which is not an event."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)

    moved = call(
        live,
        f"/api/applications/{application_id}/status",
        method="POST",
        bearer=live.token,
        body={"status": "interviewing", "note": "  recruiter screen  "},
    )
    assert moved.status == 200, moved.body[:200]
    assert moved.json() == {
        "outcome": "transitioned",
        "status": "interviewing",
        "from_status": "applied",
    }
    assert _events(engine) == [
        ("created", "applied", None, "web"),
        ("status_change", "interviewing", "recruiter screen", "web"),
    ]

    again = call(
        live,
        f"/api/applications/{application_id}/status",
        method="POST",
        bearer=live.token,
        body={"status": "interviewing"},
    )
    assert again.status == 200
    assert again.json()["outcome"] == "unchanged"
    assert len(_events(engine)) == 2

    payload = call(live, "/api/applied", bearer=live.token).json()
    assert payload["rows"][0]["status"] == "interviewing"
    assert payload["counts"]["submitted"] == 1
    assert payload["counts"]["responded"] == 1


def test_a_note_sent_with_a_move_to_the_held_status_is_refused_not_dropped(
    live: Live, engine: Engine
) -> None:
    """Answering 200 `unchanged` here would tell the page its note was saved. 409, and nothing
    written; the note route is where a note on its own goes."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)

    refused = call(
        live,
        f"/api/applications/{application_id}/status",
        method="POST",
        bearer=live.token,
        body={"status": "applied", "note": "chased by email"},
    )
    assert refused.status == 409
    assert len(_events(engine)) == 1


def _local_day(moment: datetime) -> str:
    """The local calendar day a naive-UTC stamp falls on, as the page and `--at` read days."""
    return moment.replace(tzinfo=UTC).astimezone().date().isoformat()


def _submitted_days_ago(engine: Engine, application_id: int, days: int) -> datetime:
    """Move the submission `days` into the past. Marking applied writes only a `created` event,
    which bounds nothing, so the submission is the floor (`latest_event_at`)."""
    submitted = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    with engine.begin() as conn:
        conn.execute(update(applications).where(applications.c.id == application_id)
                     .values(submitted_at=submitted))
    return submitted


def _last_event(engine: Engine) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            select(application_events.c.to_status, application_events.c.occurred_at,
                   application_events.c.detail_json)
            .order_by(application_events.c.id.desc()).limit(1)
        ).one()


def test_a_status_move_dated_in_the_past_is_stamped_on_that_day(
    live: Live, engine: Engine
) -> None:
    """T397: a rejection logged late is dated when it came, not when it was clicked."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    submitted = _submitted_days_ago(engine, application_id, 10)
    day = _local_day(submitted + timedelta(days=7))

    moved = call(live, f"/api/applications/{application_id}/status", method="POST",
                 bearer=live.token, body={"status": "rejected", "occurred_at": day})
    assert moved.status == 200, moved.body[:200]
    event_row = _last_event(engine)
    assert event_row.to_status == "rejected"
    assert _local_day(event_row.occurred_at) == day


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"status": "rejected", "occurred_at": "FUTURE"}, "in the future"),
        ({"status": "rejected", "occurred_at": "BEFORE"}, "last recorded change"),
        ({"status": "rejected", "occurred_at": "2026-13-40"}, "not a date"),
        ({"status": "interviewing", "stage": "vibes_check"}, "stage must be one of"),
        ({"status": "rejected", "stage": "onsite"}, "only with a move to interviewing"),
        ({"status": "rejected", "occurred_at": 20261201}, "must be strings"),
    ],
)
def test_a_status_date_or_stage_the_ledger_cannot_hold_is_refused_and_writes_nothing(
    live: Live, engine: Engine, body: dict[str, Any], why: str
) -> None:
    """Mutation watched failing: the route passing `occurred_at` and `stage` through unchecked
    (a future date and an unknown stage are stored, 200)."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    submitted = _submitted_days_ago(engine, application_id, 3)
    sent = dict(body)
    if sent.get("occurred_at") == "FUTURE":
        sent["occurred_at"] = _local_day(datetime.now(UTC).replace(tzinfo=None)
                                         + timedelta(days=2))
    if sent.get("occurred_at") == "BEFORE":
        sent["occurred_at"] = _local_day(submitted - timedelta(days=2))
    before = len(_events(engine))

    refused = call(live, f"/api/applications/{application_id}/status", method="POST",
                   bearer=live.token, body=sent)
    assert refused.status == 400, refused.body[:200]
    assert why in refused.body.decode()
    assert len(_events(engine)) == before


def test_a_re_apply_cannot_be_dated_before_the_withdrawal_it_undoes(
    live: Live, engine: Engine
) -> None:
    """The ledger reads in `occurred_at` order. Mutation watched failing: bounding by
    `submitted_at` (the first application's), which accepts a re-apply dated before the
    withdrawal."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    submitted = _submitted_days_ago(engine, application_id, 10)
    withdrawn = call(live, f"/api/applications/{application_id}/status", method="POST",
                     bearer=live.token, body={"status": "withdrawn",
                                              "occurred_at": _local_day(submitted + timedelta(days=5))})
    assert withdrawn.status == 200, withdrawn.body[:200]

    refused = call(live, f"/api/applications/{application_id}/status", method="POST",
                   bearer=live.token, body={"status": "applied",
                                            "occurred_at": _local_day(submitted + timedelta(days=2))})
    assert refused.status == 400
    assert "last recorded change" in refused.body.decode()


def test_a_move_to_interviewing_carries_its_stage(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)

    moved = call(live, f"/api/applications/{application_id}/status", method="POST",
                 bearer=live.token, body={"status": "interviewing", "stage": "technical"})
    assert moved.status == 200
    event_row = _last_event(engine)
    assert (event_row.to_status, event_row.detail_json) == ("interviewing", {"stage": "technical"})
    # Idempotency is unchanged: the same status again, with a date or a stage, is no event.
    again = call(live, f"/api/applications/{application_id}/status", method="POST",
                 bearer=live.token, body={"status": "interviewing", "stage": "onsite"})
    assert again.json()["outcome"] == "unchanged"
    assert _last_event(engine).detail_json == {"stage": "technical"}


@pytest.mark.parametrize(
    "body",
    [
        {"status": "interested"},
        {"status": "hired"},
        {"status": 3},
        {},
        {"status": "rejected", "note": 7},
        {"status": "rejected", "note": "x" * 2_001},
    ],
)
def test_a_status_body_outside_the_contract_is_refused_and_writes_nothing(
    live: Live, engine: Engine, body: dict[str, Any]
) -> None:
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)

    refused = call(
        live,
        f"/api/applications/{application_id}/status",
        method="POST",
        bearer=live.token,
        body=body,
    )
    assert refused.status == 400
    assert len(_events(engine)) == 1
    # The paired acceptance, so a route that refused everything could not pass the test.
    accepted = call(
        live,
        f"/api/applications/{application_id}/status",
        method="POST",
        bearer=live.token,
        body={"status": "rejected", "note": "x" * 2_000},
    )
    assert accepted.status == 200


def test_an_unknown_application_is_404_on_every_application_route(
    live: Live, engine: Engine
) -> None:
    for path, method, body in (
        ("/api/applications/999/status", "POST", {"status": "rejected"}),
        ("/api/applications/999/note", "POST", {"note": "hello"}),
        ("/api/applications/999/events", "GET", None),
    ):
        response = call(live, path, method=method, bearer=live.token, body=body)
        assert response.status == 404, path
        # Mounted and refusing, not absent: an absent route also answers 404, with this text.
        assert b"is not a route" not in response.body, path
        assert call(live, path, method=method, bearer=None, body=body).status == 401
    assert _events(engine) == []


_ID_ROUTES = (
    ("/api/queue/{id}", "GET"),
    ("/api/queue/{id}/applied", "POST"),
    ("/api/applied/{id}/unfollowup", "POST"),  # `followup` refuses a dateless body first
    ("/api/applications/{id}/events", "GET"),
    ("/api/pdf/{id}", "GET"),
    ("/api/postings/{id}/diff?from=1&to=2", "GET"),
    ("/api/runs/{id}", "GET"),
)


@pytest.mark.parametrize(("route", "method"), _ID_ROUTES)
def test_a_path_id_past_sqlites_integer_is_answered_not_dropped(
    live: Live, route: str, method: str
) -> None:
    """20 digits overflow SQLite's INTEGER; the server must still answer (T337)."""
    response = call(live, route.format(id="9" * 20), method=method, bearer=live.token)
    assert response.status == 404, response.body[:200]
    # The control: the largest id the cap admits still reaches the mounted route.
    mounted = call(live, route.format(id="9" * 18), method=method, bearer=live.token)
    assert b"is not a route" not in mounted.body, mounted.body[:200]


def test_withdrawing_through_the_status_route_returns_the_lead_and_reapplying_removes_it(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """The queue follows the status whichever route moves it: the list, read off the store, AND
    the lead's folder, which only `_reconcile` moves — so the folder is what pins that it runs."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)
    assert len(standing) == 1, "no folder, so the moves below are unfalsifiable"
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    assert call(live, "/api/queue", bearer=live.token).json()["rows"] == []
    assert _queue_folders(ctx.queue_root / "_applied") == standing

    path = f"/api/applications/{application_id}/status"
    call(live, path, method="POST", bearer=live.token, body={"status": "withdrawn"})
    queue = call(live, "/api/queue", bearer=live.token).json()["rows"]
    assert [row["posting_id"] for row in queue] == [posting_id]
    assert _queue_folders(ctx.queue_root) == standing

    call(live, path, method="POST", bearer=live.token, body={"status": "applied"})
    assert call(live, "/api/queue", bearer=live.token).json()["rows"] == []
    assert _queue_folders(ctx.queue_root / "_applied") == standing


def test_a_note_is_logged_without_moving_the_status_or_the_rows_source(
    live: Live, engine: Engine
) -> None:
    """A note is not a state event, so the row's `source` — where its CURRENT state came from —
    stays `import` after a note written from the web."""
    with engine.begin() as conn:
        job_id = _undelivered(conn, "two")
        create_application(conn, job_id=job_id, status="applied", source="import")
    application_id = _application_id(engine, job_id)

    noted = call(
        live,
        f"/api/applications/{application_id}/note",
        method="POST",
        bearer=live.token,
        body={"note": "emailed the recruiter"},
    )
    assert noted.status == 200, noted.body[:200]
    assert noted.json()["outcome"] == "noted"

    row = call(live, "/api/applied", bearer=live.token).json()["rows"][0]
    assert row["status"] == "applied"
    assert row["source"] == "import"

    for blank in ({"note": "   "}, {}, {"note": None}):
        refused = call(
            live,
            f"/api/applications/{application_id}/note",
            method="POST",
            bearer=live.token,
            body=blank,
        )
        assert refused.status == 400
    assert [event[0] for event in _events(engine)] == ["created", "note"]


def test_the_events_route_lists_the_ledger_oldest_first(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    application_id = _application_id(engine, job_id)
    base = f"/api/applications/{application_id}"
    call(live, f"{base}/note", method="POST", bearer=live.token, body={"note": "sent"})
    call(live, f"{base}/status", method="POST", bearer=live.token,
         body={"status": "interviewing", "stage": "technical"})
    call(live, f"{base}/status", method="POST", bearer=live.token, body={"status": "rejected"})

    events = call(live, f"{base}/events", bearer=live.token).json()["events"]
    # Group D (18): the stage a move into interviewing named rides on that event alone.
    # Mutation watched failing: the payload not sending `stage` (KeyError).
    assert [
        (event["event_type"], event["from_status"], event["to_status"], event["note"],
         event["stage"])
        for event in events
    ] == [
        ("created", None, "applied", None, None),
        ("note", None, None, "sent", None),
        ("status_change", "applied", "interviewing", None, "technical"),
        ("status_change", "interviewing", "rejected", None, None),
    ]
    assert all(event["occurred_at"].endswith("+00:00") for event in events)
    assert {event["source"] for event in events} == {"web"}


def test_an_application_with_nothing_logged_for_three_weeks_reads_as_quiet(
    live: Live, engine: Engine
) -> None:
    """Quiet is `applied` AND no event of any type for 21 days. Each other row breaks exactly one
    half: too recent, an interview under way, and — the one that pins "any type" — an old
    application the owner has since written a note on."""
    now = utcnow()
    with engine.begin() as conn:
        old = _undelivered(conn, "old")
        recent = _undelivered(conn, "recent")
        interviewing = _undelivered(conn, "interviewing")
        noted = _undelivered(conn, "noted")
        create_application(
            conn, job_id=old, status="applied", occurred_at=now - timedelta(days=22)
        )
        create_application(
            conn, job_id=recent, status="applied", occurred_at=now - timedelta(days=20)
        )
        interviewing_id = create_application(
            conn, job_id=interviewing, status="applied", occurred_at=now - timedelta(days=40)
        )
        conn.execute(
            update(applications)
            .where(applications.c.id == interviewing_id)
            .values(status="interviewing")
        )
        create_application(
            conn, job_id=noted, status="applied", occurred_at=now - timedelta(days=30)
        )
    call(
        live,
        f"/api/applications/{_application_id(engine, noted)}/note",
        method="POST",
        bearer=live.token,
        body={"note": "phone screen booked"},
    )

    payload = call(live, "/api/applied", bearer=live.token).json()
    quiet = {row["company"]: row["quiet"] for row in payload["rows"]}
    assert quiet == {
        "Acme old": True,
        "Acme recent": False,
        "Acme interviewing": False,
        "Acme noted": False,
    }
    assert payload["counts"]["quiet"] == 1
    old_row = next(row for row in payload["rows"] if row["company"] == "Acme old")
    assert old_row["last_activity_at"].endswith("+00:00")

# --------------------------------------------------------------------------- the rejected list


def _rejected_store(engine: Engine) -> dict[str, int]:
    """Four delivered leads under the one blocking identity: one cleared, two rejected — one of
    which the final gate calls eligible — and one rejected AND closed, which drains to `_closed`.
    The verdicts are asserted, so the list below cannot pass on a premise the engine stopped
    holding."""
    with engine.begin() as conn:
        _profile(conn, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
        ids = {
            key: _deliver(conn, key, body=body, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)[0]
            # `contested` is delivered BEFORE `barred`, so the newest-first default would list it
            # second: only the gate-first sort can put it on top.
            for key, body in (
                ("clear", JD_ELIGIBLE),
                ("contested", JD_INELIGIBLE),
                ("barred", JD_INELIGIBLE),
                ("gone", JD_INELIGIBLE),
            )
        }
        for key in ("barred", "contested", "gone"):
            assert (
                _judge(conn, ids[key], JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
                == "ineligible"
            )
        _gate(
            conn, ids["contested"], JD_INELIGIBLE, "eligible",
            facts=BLOCKING_FACTS, policy=BLOCKING_POLICY,
        )
        conn.execute(
            update(postings).where(postings.c.id == ids["gone"]).values(status="closed")
        )
    return ids


def test_the_rejected_list_is_the_queues_ineligible_count_with_gate_disagreements_first(
    live: Live, engine: Engine
) -> None:
    """`GET /api/rejected` lists exactly the leads the queue only counts as `ineligible` — not
    the cleared one, and not the closed one, which closed outranks — and puts the one the final
    gate called eligible first, because rules and gate disagreeing is the likeliest false reject."""
    ids = _rejected_store(engine)

    payload = call(live, "/api/rejected", bearer=live.token).json()
    listed = [row["posting_id"] for row in payload["rows"]]
    assert sorted(listed) == sorted([ids["barred"], ids["contested"]])
    assert listed[0] == ids["contested"]
    assert payload["rows"][0]["judge_verdict"] == "eligible"
    assert payload["counts"] == {"total": 2, "gate_eligible": 1, "disputed": 0}

    queue = call(live, "/api/queue", bearer=live.token).json()["counts"]
    assert queue["ineligible"] == payload["counts"]["total"]
    assert call(live, "/api/rejected", bearer=None).status == 401


def test_a_dispute_is_recorded_without_moving_the_lead_and_can_be_withdrawn(
    live: Live, engine: Engine
) -> None:
    """A dispute changes no verdict and no lane: the lead stays on the rejected list and in the
    queue's `ineligible` count. Its flag and count are what change."""
    ids = _rejected_store(engine)

    disputed = call(
        live, f"/api/queue/{ids['barred']}/disputed", method="POST", bearer=live.token
    )
    assert disputed.json() == {"outcome": "disputed"}
    payload = call(live, "/api/rejected", bearer=live.token).json()
    flags = {row["posting_id"]: row["disputed"] for row in payload["rows"]}
    assert flags == {ids["barred"]: True, ids["contested"]: False}
    assert payload["counts"]["disputed"] == 1
    assert call(live, "/api/queue", bearer=live.token).json()["counts"]["ineligible"] == 2

    undone = call(
        live, f"/api/queue/{ids['barred']}/undispute", method="POST", bearer=live.token
    )
    assert undone.json() == {"outcome": "undisputed"}
    assert call(live, "/api/rejected", bearer=live.token).json()["counts"]["disputed"] == 0
    assert (
        call(live, "/api/queue/999999/disputed", method="POST", bearer=live.token).status == 404
    )


# -------------------------------------------------------------------------------------- counts


def test_uncertain_is_never_summed_into_the_eligible_count(live: Live, engine: Engine) -> None:
    """`eligible` is the affirmatively-eligible count and the headline yield; `uncertain` is its
    own visible bucket. Folding the two would be the same error as folding an abstain into a
    neighbour, and on this corpus it is a 2x overstatement of the yield.

    Both verdicts are written by the real engine under the live profile's identity, so a wired
    `eligible: 1` here cannot come from a hand-written constant.
    """
    with engine.begin() as conn:
        _profile(conn)
        clear, _ = _deliver(conn, "clear", body=JD_ELIGIBLE)
        # `JD_UNCERTAIN_STATED`, not `JD_UNCERTAIN`: `in_queue` counts the APPLY lane, and since
        # A3 a body carrying no requirement row at all is held for review — which would make
        # `in_queue` 1 and, worse, make the `eligible != in_queue` discriminator below pass for
        # the wrong reason. This body abstains on a stated requirement instead, so the lead is
        # genuinely `uncertain` AND genuinely in the apply lane.
        vague, _ = _deliver(conn, "vague", body=JD_UNCERTAIN_STATED)
        assert _judge(conn, clear, JD_ELIGIBLE) == "eligible"
        assert _judge(conn, vague, JD_UNCERTAIN_STATED) == "uncertain"

    payload = call(live, "/api/queue", bearer=live.token).json()
    verdicts = {row["posting_id"]: row["verdict"] for row in payload["rows"]}
    assert verdicts == {clear: "eligible", vague: "uncertain"}

    counts = payload["counts"]
    assert counts["in_queue"] == 2
    assert counts["eligible"] == 1
    assert counts["uncertain"] == 1
    # Stated as its own assertion because the sum is the specific defect: an implementation that
    # counted "eligible or uncertain" reports 2 and passes an `>= 1` check.
    assert counts["eligible"] != counts["in_queue"]


def test_counts_report_ineligible_as_its_own_cell_and_keep_it_out_of_the_queue(
    live: Live, engine: Engine
) -> None:
    """An ineligible lead is not work, so it is not a row — but it IS a number.

    Both halves matter and they fail differently. Dropping the row without counting it makes
    `in_queue` an unexplained remainder, which is the same defect as an unreported abstain.
    Counting it without dropping the row leaves the page disagreeing with the folder tree, since
    `reconcile_queue` drains the folder to `_ineligible`.

    The verdicts are asserted before the payload is read, so `ineligible: 1` cannot come from a
    hand-written constant — and `assert ... == "ineligible"` is the premise stated out loud: if
    the engine stops calling this body ineligible, this fails instead of passing vacuously.
    """
    with engine.begin() as conn:
        _profile(conn, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
        clear, _ = _deliver(
            conn, "clear", body=JD_ELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY
        )
        barred, _ = _deliver(
            conn, "barred", body=JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY
        )
        assert (
            _judge(conn, barred, JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
            == "ineligible"
        )
        # `JD_ELIGIBLE` rather than `JD_UNCERTAIN`: the claim under test is that a NON-ineligible
        # lead is still listed, and a zero-requirement body is now held for review on its own,
        # which would move the lead out of `rows` for a reason this test is not about.
        assert (
            _judge(conn, clear, JD_ELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY)
            != "ineligible"
        )

    payload = call(live, "/api/queue", bearer=live.token).json()
    shown = {row["posting_id"] for row in payload["rows"]}
    assert barred not in shown, "an ineligible lead was listed as work"
    assert clear in shown, "a non-ineligible lead must still be listed"

    counts = payload["counts"]
    assert counts["ineligible"] == 1
    assert counts["in_queue"] == 1
    # Its own cell, never folded into a neighbour: an implementation that added it to `uncertain`
    # or left it inside `in_queue` reports 2 here and passes any `>= 1` check.
    assert counts["in_queue"] == counts["eligible"] + counts["uncertain"]


def test_every_row_carries_the_gates_own_verdict_and_it_is_counted_apart_from_the_rules_one(
    live: Live, engine: Engine
) -> None:
    """The final gate's verdict on the ROW and in its own three cells.

    The store has carried it since T42 and `classify` has read it since D-489; nothing emitted it,
    so a lead the gate read as `uncertain` was indistinguishable on the page from one it cleared.

    Three leads with the SAME body and therefore the same RULES verdict, so the only thing that
    differs between them is the gate. That is what makes this test discriminating: an
    implementation that echoed `verdict` into `judge_verdict` reports `eligible` three times and
    fails on the `uncertain` row, and one that treated "no gate row" as a clear reports
    `judge_eligible: 2`.

    The gate verdicts are written through `record_gate_verdict` and asserted on the payload rather
    than read back through the same query that produced them.
    """
    with engine.begin() as conn:
        _profile(conn)
        held, _ = _deliver(conn, "held", body=JD_ELIGIBLE)
        cleared, _ = _deliver(conn, "cleared", body=JD_ELIGIBLE)
        silent, _ = _deliver(conn, "silent", body=JD_ELIGIBLE)
        _gate(conn, held, JD_ELIGIBLE, "uncertain")
        _gate(conn, cleared, JD_ELIGIBLE, "eligible")

    payload = call(live, "/api/queue", bearer=live.token).json()
    rows = {row["posting_id"]: row for row in payload["rows"]}
    assert set(rows) == {held, cleared, silent}
    assert rows[held]["judge_verdict"] == "uncertain"
    assert rows[cleared]["judge_verdict"] == "eligible"
    # `None`, never omitted and never "eligible": no gate row exists for this lead, and "the gate
    # has not spoken" is not "the gate cleared it".
    assert rows[silent]["judge_verdict"] is None
    # The RULES verdict is untouched on all three, which is what makes the two columns two
    # opinions rather than one renamed twice.
    assert [rows[pid]["verdict"] for pid in (held, cleared, silent)] == ["eligible"] * 3

    counts = payload["counts"]
    assert counts["judge_uncertain"] == 1
    assert counts["judge_eligible"] == 1
    assert counts["judge_unjudged"] == 1
    # Stated out loud because the sum is the specific defect: an implementation that folded the
    # gate's uncertain into its eligible reports `judge_eligible: 2` and passes any `>= 1` check.
    assert counts["judge_eligible"] != counts["eligible"]
    assert counts["eligible"] == 3

    # `detail_payload` serializes one row with no list around it, through the same `_row_json`.
    # Asserted here so the field cannot exist on the list and be absent in the pane.
    detail = call(live, f"/api/queue/{held}", bearer=live.token).json()
    assert detail["row"]["judge_verdict"] == "uncertain"


def test_every_row_carries_the_gates_seniority_reading_the_badge_is_keyed_on(
    live: Live, engine: Engine
) -> None:
    """`judge_seniority_above_band` on the wire, as the boolean `QueueRowItem` keys its badge on.

    `types.ts` has said "the server has always sent this" since D-504. It never had: `_row_json`
    fed the reading into `classify` and dropped it, so the badge could not render against any
    real server and the test that covered it set the field in a fixture by hand.

    The hold is ARMED here because the store deliberately leaves the column at its inert
    `"unclear"` while it is off (`delivered_unapplied` does not run the seniority read at all),
    so an armed hold is the only state in which the wire can carry a `True`. Under it the
    above-band lead is held for review, and the field rides on THAT row too — `_row_json`
    serializes both lanes — while the cleared lead reads `False`, never an omitted key.
    """
    with engine.begin() as conn:
        _profile(conn)
        senior, _ = _deliver(conn, "senior", body=JD_ELIGIBLE)
        junior, _ = _deliver(conn, "junior", body=JD_ELIGIBLE)
        _gate(conn, senior, JD_ELIGIBLE, "eligible", seniority_fit="no")
        _gate(conn, junior, JD_ELIGIBLE, "eligible", seniority_fit="yes")
    config = live.server.deps.ctx.settings.config_dir / "config.toml"
    config.write_text("[gate]\nseniority_hold = true\n", encoding="utf-8")

    payload = call(live, "/api/queue", bearer=live.token).json()
    apply_rows = {row["posting_id"]: row for row in payload["rows"]}
    review_rows = {row["posting_id"]: row for row in payload["review"]}
    # The control: the hold really is armed, or the `True` below could not be reached.
    assert review_rows[senior]["review_reason"] == "seniority_judged_above_band"
    assert review_rows[senior]["judge_seniority_above_band"] is True
    assert apply_rows[junior]["judge_seniority_above_band"] is False
    # Same field through `_row_json`'s single-row path, so it cannot exist on the list and be
    # absent in the pane -- the assertion its `judge_verdict` and `form_question` siblings
    # already carry. **The second one is the one that matters**: `_row_json` feeds this reading
    # into `review_gate.classify`, so a pane that does not read it does not merely lose a badge.
    # MEASURED against the unfixed code: the pane returned `review_reason: None` for a lead the
    # list held as `seniority_judged_above_band` -- it reported NO HOLD AT ALL on the surface
    # where the reader decides whether to apply.
    detail = call(live, f"/api/queue/{senior}", bearer=live.token).json()["row"]
    assert detail["judge_seniority_above_band"] is True
    assert detail["review_reason"] == "seniority_judged_above_band"


def test_a_rows_years_asked_comes_from_the_real_evaluation(live: Live, engine: Engine) -> None:
    """`years_asked` travels from the stored engine evaluation to the list and the detail row.

    Built with `evaluate` + `write_evaluation`: a hand-written rationale would pass against any
    parser that matched the same literal, not against the engine's current wording.
    """
    facts = Facts(
        work_authorization=WorkAuthFact(
            status="citizen", jurisdiction="us", needs_sponsorship=False
        ),
        total_years_experience=1,
    )
    policy = Policy()
    with engine.begin() as conn:
        bar, _ = _deliver(
            conn,
            "years",
            body="At least 10 years of total experience required.",
            facts=facts,
            policy=policy,
        )
        plain, _ = _deliver(
            conn,
            "plain",
            body="Applicants must be authorized to work in the United States.",
            facts=facts,
            policy=policy,
        )

    payload = call(live, "/api/queue", bearer=live.token).json()
    listed = {
        row["posting_id"]: row for lane in ("rows", "review") for row in payload[lane]
    }
    assert listed[bar]["years_asked"] == 10
    assert listed[plain]["years_asked"] is None
    # Detail serializes through `_row_json` too, so the field cannot exist on the list only.
    detail = call(live, f"/api/queue/{bar}", bearer=live.token).json()["row"]
    assert detail["years_asked"] == 10
    assert call(live, f"/api/queue/{plain}", bearer=live.token).json()["row"]["years_asked"] is None


def test_moving_a_senior_job_to_next_up_and_back(live: Live, engine: Engine) -> None:
    """T430 over the wire, on the judge's body reading (the title band is covered beside the other
    standing readers). A second hold on the job is NOT withdrawn: only the two seniority readings
    are the owner's to overrule here."""
    with engine.begin() as conn:
        _profile(conn)
        senior, _ = _deliver(conn, "senior", body=JD_ELIGIBLE)
        blocked, _ = _deliver(conn, "blocked", body=JD_ELIGIBLE, title="Platform Specialist")
        _gate(conn, senior, JD_ELIGIBLE, "eligible", seniority_fit="no")
        _gate(conn, blocked, JD_ELIGIBLE, "eligible", seniority_fit="no")
    config = live.server.deps.ctx.settings.config_dir / "config.toml"
    config.write_text("[gate]\nseniority_hold = true\n", encoding="utf-8")

    def lanes() -> dict[int, tuple[str, str | None, bool]]:
        page = call(live, "/api/queue", bearer=live.token).json()
        listed = {
            row["posting_id"]: (lane, row["review_reason"], row["marked_not_senior"])
            for lane in ("rows", "review")
            for row in page[lane]
        }
        for posting_id, (_lane, reason, marked) in listed.items():
            pane = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()["row"]
            assert (pane["review_reason"], pane["marked_not_senior"]) == (reason, marked)
        return listed

    held = {
        senior: ("review", "seniority_judged_above_band", False),
        blocked: ("review", "role_unconfirmed", False),
    }
    assert lanes() == held
    for posting_id in (senior, blocked):
        path = f"/api/queue/{posting_id}/not-senior"
        assert call(live, path, method="POST", bearer=live.token).json() == {
            "outcome": "not_senior"
        }
    assert lanes() == {
        senior: ("rows", None, True),
        blocked: ("review", "role_unconfirmed", True),
    }
    for posting_id in (senior, blocked):
        path = f"/api/queue/{posting_id}/senior"
        assert call(live, path, method="POST", bearer=live.token).json() == {"outcome": "senior"}
    assert lanes() == held
    missing = call(live, "/api/queue/999999/not-senior", method="POST", bearer=live.token)
    assert missing.status == 404


def test_a_form_hard_stop_reaches_the_page_with_the_question_it_quotes(
    live: Live, engine: Engine
) -> None:
    """T91 on the wire. The reason and its EVIDENCE travel together, and they have to: this is the
    one hold whose requirement is nowhere in the job description the pane renders beside it, so a
    chip that could not quote the form would send the reader to a JD that says nothing about it.

    The cache is written through the real sweep with a stub fetcher, so this pins the whole server
    path — store read, catalog match, `classify`, `_row_json` — rather than a hand-set field.
    """
    from boardwatch.delivery.form_questions import sweep_form_questions  # noqa: PLC0415

    question = "Are you currently a U. S. citizen?"

    class _Result:
        content = json.dumps(
            {"questions": [{"label": question, "description": None, "fields": []}]}
        ).encode()
        not_modified = False

    class _Fetcher:
        def get(self, url: str) -> _Result:
            return _Result()

    with engine.begin() as conn:
        _profile(conn)
        held, _ = _deliver(
            conn, "form", body=JD_ELIGIBLE,
            url="https://job-boards.greenhouse.io/tenet3/jobs/8810809002",
        )
        clear, _ = _deliver(conn, "clear", body=JD_ELIGIBLE)
    # `connect`, not `begin`: the sweep owns its own transaction boundaries — it ends the read
    # transaction before the first GET and commits each response on its own — so a caller-owned
    # `begin()` block would be closed under it after the first row.
    with engine.connect() as conn:
        sweep_form_questions(conn, fetcher=_Fetcher(), budget=10)  # type: ignore[arg-type]

    payload = call(live, "/api/queue", bearer=live.token).json()
    apply_rows = {row["posting_id"]: row for row in payload["rows"]}
    review_rows = {row["posting_id"]: row for row in payload["review"]}
    assert review_rows[held]["review_reason"] == "form_question_hard_stop"
    assert review_rows[held]["form_question"] == question
    # The two lists PARTITION the delivered set, and this is the assertion that says so. The
    # page splits them with two separate `lane()` calls; one of them omitting the form input
    # leaves the held lead in BOTH lists, and every other assertion here passes against that.
    assert held not in apply_rows
    assert clear not in review_rows
    # The lead is held WITHOUT a verdict being written: the form is not the frozen JD, so the
    # eligibility gate's own answer is untouched and still says this lead is eligible.
    assert review_rows[held]["verdict"] == "eligible"
    # The control: the non-Greenhouse lead is unheld, and the key is present as `null` rather
    # than omitted, so the page can tell "no hard stop" from "an older server".
    assert apply_rows[clear]["review_reason"] is None
    assert apply_rows[clear]["form_question"] is None
    # Same field through `_row_json`'s single-row path, so it cannot exist on the list and be
    # absent in the detail pane.
    detail = call(live, f"/api/queue/{held}", bearer=live.token).json()
    assert detail["row"]["form_question"] == question


def test_counts_report_the_last_finished_run(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        run_id = _run(conn)
        _deliver(conn, "delivered", run_id=run_id)
        _deliver(conn, "older", run_id=None)

    counts = call(live, "/api/queue", bearer=live.token).json()["counts"]
    assert counts["delivered_last_run"] == 1
    assert counts["last_run_finished"] == NOW.replace(tzinfo=UTC).isoformat()


# -------------------------------------------------------------------------------------- details


def test_a_lead_with_no_current_version_serves_a_body_unavailable_detail(
    live: Live, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`jd_body: null` and HTTP 200, never a 500.

    The two existing readers of a frozen body disagree about this case —
    `eligibility/audit.py` tolerates it, `projection/posting.py` raises — and the API picks
    tolerate and says so, because a detail request that raised would take a whole page down over
    one missing row.

    The state is induced rather than seeded: `artifacts` FKs to `posting_versions`, which FKs to
    `postings`, so the join that finds a delivered lead cannot yield a row whose version is gone.
    `current_posting_versions` is therefore emptied for BOTH of its consumers on this path — the
    store's detail read and the API's live-coverage read — which is the state the tolerate branch
    exists for and the state in which a `[posting_id]` subscript would raise.
    """
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    # The control first, against the real store: a lead WITH a version reports its frozen body,
    # so `jd_body is None` below is a change in behaviour and not the only thing this can return.
    present = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()
    assert present["jd_body"] == JD_ELIGIBLE

    for module in ("boardwatch.store.delivery_queries", "boardwatch.delivery.api"):
        monkeypatch.setattr(f"{module}.current_posting_versions", lambda *a, **k: {})

    absent = call(live, f"/api/queue/{posting_id}", bearer=live.token)
    assert absent.status == 200
    payload = absent.json()
    assert payload["jd_body"] is None
    assert payload["row"]["posting_id"] == posting_id
    assert payload["row"]["thin_jd"] is True


def test_a_detail_carries_the_rule_that_fired_and_its_quoted_span(
    live: Live, engine: Engine
) -> None:
    """A `rule` entry is what the evidence list renders. The quote is sliced from the frozen
    version body by `load_audit`, so it has to be a real substring of it."""
    with engine.begin() as conn:
        _profile(conn)
        posting_id, _job = _deliver(conn, "one", body=JD_ELIGIBLE)
        _judge(conn, posting_id, JD_ELIGIBLE)

    payload = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()
    evidence = [entry for entry in payload["requirements"] if entry["rule"] is not None]
    assert evidence, "the audit rows did not reach the payload"
    for entry in evidence:
        assert set(entry) == {
            "requirement",
            "covered",
            "rule",
            "disposition",
            "profile_field",
            "quote",
            "quote_start",
            "rationale",
        }
        assert entry["disposition"] is not None
        if entry["quote"] is not None:
            assert entry["quote"] in JD_ELIGIBLE


def test_a_quote_says_which_of_two_identical_phrases_it_is(live: Live, engine: Engine) -> None:
    """The body says the same words twice; every quote must be found AT the place it names, and the
    emoji in front makes a byte or UTF-16 offset wrong."""
    body = "\U0001f44b " + JD_INELIGIBLE + " We build software. " + JD_INELIGIBLE
    with engine.begin() as conn:
        _profile(conn)
        posting_id, _job = _deliver(conn, "one", body=body)
        _judge(conn, posting_id, body)

    payload = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()
    quoted = [entry for entry in payload["requirements"] if entry.get("quote")]
    assert quoted, "no quoted requirement reached the payload"
    for entry in quoted:
        start = entry["quote_start"]
        assert body[start : start + len(entry["quote"])] == entry["quote"]


@pytest.mark.parametrize(
    ("verb", "undo", "key", "held"),
    [
        ("skip", "unskip", "skipped", skipped_job_ids),
        ("manual", "unmanual", "manual", manual_job_ids),
    ],
)
def test_undoing_a_batch_leaves_an_earlier_decision_alone(
    live: Live,
    engine: Engine,
    verb: str,
    undo: str,
    key: str,
    held: Callable[[Connection], dict[int, str]],
) -> None:
    """One window decided job one. A stale second window sends both, and its undo sends back what
    the answer says was changed: job one must stay decided."""
    with engine.begin() as conn:
        _, job_one = _deliver(conn, "one")
        _, job_two = _deliver(conn, "two")

    def post(route: str, ids: list[int]) -> dict[str, Any]:
        answer = call(
            live, f"/api/queue/{route}", method="POST", bearer=live.token,
            body={"job_ids": ids},
        )
        assert answer.status == 200
        return dict(answer.json())

    assert post(verb, [job_one])[key] == [job_one]
    both = post(verb, [job_one, job_two])
    assert both == {key: [job_two], "failed": [], "already": [job_one]}
    post(undo, both[key])
    with engine.connect() as conn:
        assert set(held(conn)) == {job_one}


def test_a_detail_for_an_undelivered_posting_is_a_404(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    assert call(live, "/api/queue/999999", bearer=live.token).status == 404
    assert call(live, f"/api/queue/{posting_id}", bearer=live.token).status == 200


# --------------------------------------------------------------------------------------- reveal


def test_reveal_is_post_only_and_reports_the_platforms_capability(
    ctx: ApiContext, engine: Engine
) -> None:
    """The capability flag has to come from the same function that builds the argv, or the
    button can be shown on a platform where it can only fail."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    with serving(replace(ctx, platform="sunos5")) as live:
        assert (
            call(live, "/api/queue", bearer=live.token).json()["meta"]["reveal_supported"] is False
        )
        unsupported = call(
            live, f"/api/queue/{posting_id}/reveal", method="POST", bearer=live.token
        ).json()
        assert unsupported["ok"] is False
        assert "sunos5" in unsupported["reason"]

    with serving(replace(ctx, platform="darwin")) as live:
        assert (
            call(live, "/api/queue", bearer=live.token).json()["meta"]["reveal_supported"] is True
        )
        # POST-only: a GET must not reach the handler at all, or a link or an <img> would fire it.
        assert call(live, f"/api/queue/{posting_id}/reveal", bearer=live.token).status == 404
        # No folder has been synced, so nothing is launched and no subprocess runs.
        refused = call(
            live, f"/api/queue/{posting_id}/reveal", method="POST", bearer=live.token
        ).json()
        assert refused == {"ok": False, "reason": "this lead has no folder in the queue yet"}


# ----------------------------------------------------------------------------------- the runs


def test_the_runs_payload_counts_leads_from_the_artifacts_that_recorded_them(
    live: Live, engine: Engine
) -> None:
    with engine.begin() as conn:
        run_id = _run(conn)
        _deliver(conn, "a", run_id=run_id)
        _deliver(conn, "b", run_id=run_id)

    (run,) = call(live, "/api/runs", bearer=live.token).json()["runs"]
    assert run["id"] == run_id
    assert run["leads"] == 2
    assert run["postings_seen"] == 120

    assert call(live, f"/api/runs/{run_id}", bearer=live.token).status == 404


def test_the_runs_payload_carries_the_four_way_board_split(live: Live, engine: Engine) -> None:
    """/api/runs must expose partial/unchanged/failed so the web run list can reconcile the
    total; a run that never measured them reports NULL, never a fabricated 0 (D-341)."""
    with engine.begin() as conn:
        measured = _run(conn)
        conn.execute(
            update(runs)
            .where(runs.c.id == measured)
            .values(boards_partial=1, boards_unchanged=1, boards_failed=1, boards_head=1)
        )
        unmeasured = _run(conn)

    by_id = {r["id"]: r for r in call(live, "/api/runs", bearer=live.token).json()["runs"]}
    assert by_id[measured]["boards_partial"] == 1
    assert by_id[measured]["boards_unchanged"] == 1
    assert by_id[measured]["boards_failed"] == 1
    assert by_id[measured]["boards_head"] == 1  # T340's fifth member
    assert by_id[unmeasured]["boards_partial"] is None
    assert by_id[unmeasured]["boards_head"] is None
    assert by_id[unmeasured]["boards_unchanged"] is None
    assert by_id[unmeasured]["boards_failed"] is None


def test_a_runs_funnel_artifact_is_passed_through(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    with engine.begin() as conn:
        run_id = _run(conn)
    day = ctx.out_root / "2026-08-26"
    day.mkdir()
    (day / f"funnel-{run_id}.json").write_text(
        json.dumps({"run_id": run_id, "stages": [], "reconciles": True}), encoding="utf-8"
    )

    payload = call(live, f"/api/runs/{run_id}", bearer=live.token).json()
    assert payload == {"run_id": run_id, "stages": [], "reconciles": True}
    # An exact numeric name: `funnel-7.json` must never answer for run 70.
    assert call(live, f"/api/runs/{run_id}0", bearer=live.token).status == 404


def _timed_run(conn: Connection, *, minutes: int, new_count: int | None) -> int:
    """A finished delivery run that lasted `minutes`, with its own `new_count`."""
    return int(
        conn.execute(
            insert(runs).values(
                started_at=NOW - timedelta(minutes=minutes),
                finished_at=NOW,
                boards_attempted=3,
                corpus_open=120,
                new_count=new_count,
                status="ok",
            )
        ).inserted_primary_key[0]
    )


def _write_funnel(ctx: ApiContext, run_id: int, body: dict[str, Any], *, day: str) -> None:
    folder = ctx.out_root / day
    folder.mkdir(exist_ok=True)
    (folder / f"funnel-{run_id}.json").write_text(json.dumps(body), encoding="utf-8")


def test_run_trends_are_oldest_first_and_read_each_funnel(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    with engine.begin() as conn:
        first = _timed_run(conn, minutes=30, new_count=11)
        second = _timed_run(conn, minutes=50, new_count=22)
    _write_funnel(
        ctx,
        first,
        {
            "stage_durations": [{"name": "scan", "seconds": 600.5}, {"name": "tailor", "seconds": 90}],
            "stages": [
                {"name": "shortlist", "advanced": 8, "run_scoped_attribution": {"judged": 345}},
                {"name": "tailor", "advanced": 6, "run_scoped_attribution": None},
            ],
        },
        day="2026-08-25",
    )
    _write_funnel(
        ctx,
        second,
        {
            "stage_durations": [
                {"name": "scan", "seconds": 610},
                {"name": "lanes", "seconds": 5},
                {"name": "tailor", "seconds": 1500},
            ],
            "stages": [
                {"name": "shortlist", "advanced": 9, "run_scoped_attribution": {"judged": 400}},
                {"name": "tailor", "advanced": 9, "run_scoped_attribution": None},
            ],
        },
        day="2026-08-26",
    )

    payload = call(live, "/api/runs/trends", bearer=live.token).json()

    assert [point["id"] for point in payload["runs"]] == [first, second]
    # The newest run's stage order leads, then any stage only an older run timed.
    assert payload["stage_names"] == ["scan", "lanes", "tailor"]
    old, new = payload["runs"]
    assert (old["seconds"], new["seconds"]) == (30 * 60, 50 * 60)
    assert (old["new_count"], new["new_count"]) == (11, 22)
    assert (old["newly_eligible"], new["newly_eligible"]) == (345, 400)
    assert (old["resumes_built"], new["resumes_built"]) == (6, 9)
    assert old["stage_seconds"] == {"scan": 600.5, "tailor": 90.0}
    assert new["stage_seconds"] == {"scan": 610.0, "lanes": 5.0, "tailor": 1500.0}


def test_run_trends_carry_each_funnels_recorded_store_size(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    """T317. A recorded size passes through; a null field stays null; a funnel from before the
    field, an unusable value and a non-integer all read as no figure, never 0."""
    with engine.begin() as conn:
        recorded, partial, old, junk = (
            _timed_run(conn, minutes=m, new_count=1) for m in (10, 12, 14, 16)
        )
    _write_funnel(ctx, recorded, {"store_size": {"db_bytes": 5000, "wal_bytes": 0}}, day="2026-08-25")
    _write_funnel(ctx, partial, {"store_size": {"db_bytes": None, "wal_bytes": 9}}, day="2026-08-25")
    _write_funnel(ctx, old, {"stages": []}, day="2026-08-26")
    _write_funnel(ctx, junk, {"store_size": {"db_bytes": "5000", "wal_bytes": True}}, day="2026-08-26")

    by_id = {p["id"]: p for p in call(live, "/api/runs/trends", bearer=live.token).json()["runs"]}

    assert by_id[recorded]["store_size"] == {"db_bytes": 5000, "wal_bytes": 0}
    assert by_id[partial]["store_size"] == {"db_bytes": None, "wal_bytes": 9}
    assert by_id[old]["store_size"] is None
    assert by_id[junk]["store_size"] == {"db_bytes": None, "wal_bytes": None}


def test_run_trends_leave_a_gap_where_nothing_was_measured(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    with engine.begin() as conn:
        no_file = _timed_run(conn, minutes=10, new_count=None)
        old_writer = _timed_run(conn, minutes=12, new_count=4)
        bad_json = _timed_run(conn, minutes=14, new_count=5)
    # An artifact older than the stage clock and the attribution block.
    _write_funnel(ctx, old_writer, {"stage_durations": None, "stages": [{"name": "tailor"}]},
                  day="2026-08-25")
    folder = ctx.out_root / "2026-08-26"
    folder.mkdir()
    (folder / f"funnel-{bad_json}.json").write_text("{not json", encoding="utf-8")

    by_id = {p["id"]: p for p in call(live, "/api/runs/trends", bearer=live.token).json()["runs"]}

    assert set(by_id) == {no_file, old_writer, bad_json}
    for run_id in (no_file, old_writer, bad_json):
        point = by_id[run_id]
        # Absent, never 0: a zero would draw a run that built nothing in a minute.
        assert point["stage_seconds"] is None
        assert point["newly_eligible"] is None
        assert point["resumes_built"] is None
    assert by_id[no_file]["new_count"] is None
    assert by_id[old_writer]["new_count"] == 4


def test_run_trends_exclude_cli_incremental_and_unfinished_rows(
    live: Live, engine: Engine
) -> None:
    with engine.begin() as conn:
        nightly = _timed_run(conn, minutes=20, new_count=1)
        unfinished = _run(conn, finished=None)
        incremental = _timed_run(conn, minutes=20, new_count=2)
        conn.execute(update(runs).where(runs.c.id == incremental).values(incremental=True))
    # A CLI row (`top`, `doctor`, a re-render): finished and non-incremental, but its purpose is
    # `maintenance`, which is what keeps it out of every cross-run query. A scan-only run too.
    for kind in ("maintenance", "scan"):
        other = insert_run(engine, kind=kind)
        with engine.begin() as conn:
            conn.execute(
                update(runs).where(runs.c.id == other).values(finished_at=NOW, status="ok")
            )

    ids = [p["id"] for p in call(live, "/api/runs/trends", bearer=live.token).json()["runs"]]

    assert ids == [nightly]
    assert unfinished not in ids


def test_run_trends_span_the_last_thirty_nightly_runs(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        made = [_timed_run(conn, minutes=20, new_count=n) for n in range(TRENDS_LIMIT + 5)]

    ids = [p["id"] for p in call(live, "/api/runs/trends", bearer=live.token).json()["runs"]]

    assert ids == made[5:]


# ---------------------------------------------------------------------------------- the token


def test_the_token_is_stable_per_install_and_stored_at_mode_0600(tmp_path: Path) -> None:
    """Stable, not minted per launch: a per-launch token cannot be bookmarked, and it buys
    nothing because it is handed to the browser opener and lands in that process's argv either
    way."""
    config_dir = tmp_path / "cfg"
    first = load_or_create_token(config_dir)
    second = load_or_create_token(config_dir)
    assert first == second
    assert len(first) >= 32

    path = config_dir / TOKEN_FILENAME
    assert path.read_text(encoding="utf-8").strip() == first
    if os.name == "posix":
        assert oct(path.stat().st_mode & 0o777) == "0o600"

    # An empty file is treated as absent AND is replaceable: a zero-byte token would
    # authenticate a request that presented nothing, and refusing to replace one would brick the
    # command permanently on a single truncated write.
    path.write_text("   \n", encoding="utf-8")
    replaced = load_or_create_token(config_dir)
    assert replaced not in ("", first)
    assert path.read_text(encoding="utf-8").strip() == replaced
    if os.name == "posix":
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert not list(config_dir.glob(f"{TOKEN_FILENAME}.*")), "a temp file was left behind"


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_a_reused_token_file_is_tightened_to_mode_0600(tmp_path: Path) -> None:
    """A restored or copied token keeps its value but not a broader mode."""
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    path = config_dir / TOKEN_FILENAME
    path.write_text("a-restored-token-value", encoding="utf-8")
    path.chmod(0o644)

    assert load_or_create_token(config_dir) == "a-restored-token-value"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_a_missing_bundle_is_refused_with_a_named_error(
    ctx: ApiContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "boardwatch.delivery.server.static_root", lambda: tmp_path / "no-such-bundle"
    )
    with pytest.raises(BundleMissingError):
        build_server(ctx=ctx, token="t", host="127.0.0.1", port=0)


def test_an_unusable_profile_row_is_answered_not_dropped(
    live: Live, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T7 follow-up, found by review. `answers.py` reads the stored facts to prefill the
    work-authorisation answers, and T7 made that read RAISE on a malformed row instead of failing
    closed to an empty model. `ProfileRowInvalid` is a plain `ValueError`, so it matched none of
    the dispatcher's three handled types: it escaped to `ThreadingHTTPServer`'s default path,
    which prints a traceback to stderr and DROPS THE CONNECTION without a response. The browser
    then shows a bare network error for a condition that has a precise explanation.

    Answered as 503 with the COLUMN named, and deliberately not degraded to an empty prefill —
    that would hide a corrupt profile row behind a blank form field.
    """
    from boardwatch.eligibility.facts import ProfileRowInvalid

    # A real profile row has to exist, or `_profile_work_auth` returns early and never parses.
    with engine.begin() as conn:
        _profile(conn)

    def raiser(_raw: object) -> object:
        raise ProfileRowInvalid("eligibility_facts_json", "stray: Extra inputs are not permitted")

    monkeypatch.setattr("boardwatch.delivery.answers.parse_facts", raiser)

    response = call(live, "/api/answers", bearer=live.token)

    assert response.status == 503, response.body[:400]
    assert b"eligibility_facts_json" in response.body



def test_an_unusable_rules_override_is_answered_not_dropped(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed local `rules.yaml` raises `CatalogError` wherever the identity resolves; it
    used to escape and drop the connection. Answered as 503 with the parser's message."""
    from boardwatch.eligibility.catalog import CatalogError

    def raiser(*_a: object, **_k: object) -> object:
        raise CatalogError("rules.yaml: family 'x' unknown")

    monkeypatch.setattr("boardwatch.delivery.api.current_identity", raiser)
    response = call(live, "/api/form-questions", bearer=live.token)
    assert response.status == 503, response.body[:400]
    assert b"family 'x' unknown" in response.body


# -------------------------------------------------------------- the web-viewer payload contract


def test_every_queue_timestamp_carries_an_explicit_utc_offset(live: Live, engine: Engine) -> None:
    """The store holds NAIVE UTC (`core/clock.utcnow` strips tzinfo). A zone-less ISO string is
    parsed by the browser as LOCAL time, so an owner at UTC-5 read a run that finished at 12:56 PM
    as 05:56 PM. The offset is the fix, and it belongs on the wire rather than in the client:
    `new Date()` on an offset-carrying string is right in every locale.
    """
    with engine.begin() as conn:
        run_id = _run(conn)
        _deliver(conn, "one", run_id=run_id)

    payload = call(live, "/api/queue", bearer=live.token).json()

    row = payload["rows"][0]
    stamps = [payload["counts"]["last_run_finished"], row["first_seen"], row["posted_at"]]
    assert all(stamp is not None for stamp in stamps), payload["counts"]
    for stamp in stamps:
        assert stamp.endswith("+00:00"), stamp
        assert datetime.fromisoformat(stamp).tzinfo is not None, stamp
    # The instant is unchanged: the offset is attached to the stored naive value, never shifted.
    assert datetime.fromisoformat(payload["counts"]["last_run_finished"]) == NOW.replace(tzinfo=UTC)
    assert datetime.fromisoformat(payload["rows"][0]["first_seen"]) == NOW.replace(tzinfo=UTC)
    posted = (NOW - timedelta(days=3)).replace(tzinfo=UTC)  # as `_posting` stores it
    assert datetime.fromisoformat(row["posted_at"]) == posted


def test_every_run_timestamp_carries_an_explicit_utc_offset(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        _run(conn)

    run = call(live, "/api/runs", bearer=live.token).json()["runs"][0]

    for name in ("started", "finished"):
        assert run[name] is not None, run
        assert run[name].endswith("+00:00"), run[name]
    assert datetime.fromisoformat(run["finished"]) == NOW.replace(tzinfo=UTC)
    assert datetime.fromisoformat(run["started"]) == (NOW - timedelta(minutes=20)).replace(
        tzinfo=UTC
    )


def test_an_unfinished_run_still_reports_a_null_finished(live: Live, engine: Engine) -> None:
    """The control for the two above: attaching an offset must not turn "not finished yet" into
    a string. `_counts` reads only FINISHED runs, so this is the runs payload's case alone."""
    with engine.begin() as conn:
        _run(conn, finished=None)

    run = call(live, "/api/runs", bearer=live.token).json()["runs"][0]

    assert run["finished"] is None
    assert run["started"].endswith("+00:00")


def test_a_rows_locations_are_de_duplicated_and_location_is_the_first(
    live: Live, engine: Engine
) -> None:
    """The live store served "Austin, Texas, United States; Bozeman, …; …, Austin, Bozeman, …" —
    one list joined twice, with duplicates. `location` is now the PRIMARY location and `locations`
    the de-duplicated list, so the client renders "Austin, TX +1" instead of a wall of text.

    De-duplication is at the ENTRY level and case-insensitive on the trimmed entry; an entry is
    never split on its internal commas, or "Austin, TX" becomes two places.
    """
    with engine.begin() as conn:
        _deliver(conn, "one", locations=["Austin, TX", "austin, tx ", "Remote"])

    row = call(live, "/api/queue", bearer=live.token).json()["rows"][0]

    assert row["location"] == "Austin, TX"
    assert row["locations"] == ["Austin, TX", "Remote"]


def test_a_row_with_no_locations_reports_none_and_an_empty_list(live: Live, engine: Engine) -> None:
    with engine.begin() as conn:
        _deliver(conn, "one", locations=[])

    row = call(live, "/api/queue", bearer=live.token).json()["rows"][0]

    assert row["location"] is None
    assert row["locations"] == []


def test_the_answers_panel_serves_work_auth_words_not_enum_tokens(
    live: Live, engine: Engine
) -> None:
    """The panel exists to be COPIED into an employer's form. `ead_or_similar` pasted into "what
    is your work authorization status?" is a token from this program's catalog, not an answer a
    human wrote, so the profile's stored value is restated in the words the form expects.
    """
    facts = Facts(
        work_authorization=WorkAuthFact(
            status="ead_or_similar", jurisdiction="us", needs_sponsorship=False
        )
    )
    with engine.begin() as conn:
        _profile(conn, facts=facts, policy=Policy())

    work_auth = call(live, "/api/answers", bearer=live.token).json()["work_auth"]

    assert work_auth["status"] == "EAD or similar (work authorization document)"
    # Already true before this change, asserted so it stays true: a raw `True` on a form is not
    # an answer to "do you need sponsorship".
    assert work_auth["needs_sponsorship"] == "no"


def test_the_answers_panel_serves_the_jurisdiction_in_words_too(
    live: Live, engine: Engine
) -> None:
    """`us` is this catalog's token for a country, not the answer a form asks for.

    The same argument as the status above, on the field beside it: the panel exists to be COPIED,
    and a two-letter code pasted into "which country is that authorisation for?" is this program's
    vocabulary reaching an employer.
    """
    facts = Facts(
        work_authorization=WorkAuthFact(status="citizen", jurisdiction="us", needs_sponsorship=False)
    )
    with engine.begin() as conn:
        _profile(conn, facts=facts, policy=Policy())

    work_auth = call(live, "/api/answers", bearer=live.token).json()["work_auth"]

    assert work_auth["jurisdiction"] == "United States"


def test_a_jurisdiction_outside_the_catalog_is_passed_through_rather_than_refused(
    live: Live, engine: Engine
) -> None:
    """The one place this field parts company with `status`, asserted so the asymmetry is
    deliberate rather than an omission.

    An unrecognised `status` is refused because `ead_or_similar` has no meaning outside this
    program and a corrupt one must not reach a form. A jurisdiction the catalog does not declare is
    a stored value the panel already served verbatim before it was restated at all, so refusing it
    would take a working panel to a 422 over a field restating was only ever meant to improve.
    Passed through unchanged, and never dropped: a blank would hide the stored fact entirely.
    """
    facts = Facts(work_authorization=WorkAuthFact(status="citizen", jurisdiction="zz"))
    with engine.begin() as conn:
        _profile(conn, facts=facts, policy=Policy())

    response = call(live, "/api/answers", bearer=live.token)

    assert response.status == 200, response.body[:400]
    assert response.json()["work_auth"]["jurisdiction"] == "zz"


#: The catalog's own `work_auth.status` vocabulary, read from the BUNDLED rules rather than
#: respelled here: the choice vocabulary belongs to the catalog (D-P2-4), and a list retyped in a
#: test would go on passing after the catalog gained a sixth member.
WORK_AUTH_STATUS_CHOICES: tuple[str, ...] = next(
    field.choices
    for field in load_rules(Path("/nonexistent")).family("work_auth").fields
    if field.name == "status"
)


@pytest.mark.parametrize("status", WORK_AUTH_STATUS_CHOICES)
def test_every_declared_work_auth_status_has_words(status: str) -> None:
    """The mapping is CLOSED over the catalog's declared choices. Parametrised over the catalog so
    a new member ships with words or fails here — a member with none would otherwise reach an
    employer's form as a raw token, which is the bug this closes."""
    assert status in WORK_AUTH_STATUS_WORDS
    assert WORK_AUTH_STATUS_WORDS[status] != status


#: The catalog's own `work_auth.jurisdiction` vocabulary, read from the BUNDLED rules for the same
#: reason the status list above is.
WORK_AUTH_JURISDICTION_CHOICES: tuple[str, ...] = next(
    field.choices
    for field in load_rules(Path("/nonexistent")).family("work_auth").fields
    if field.name == "jurisdiction"
)


@pytest.mark.parametrize("jurisdiction", WORK_AUTH_JURISDICTION_CHOICES)
def test_every_declared_work_auth_jurisdiction_has_words(jurisdiction: str) -> None:
    """Closed over the catalog's declared choices, so a new member ships with words. Unlike the
    status mapping this one does not REFUSE an unlisted value, which is exactly why its coverage
    has to be asserted here: a missing member would otherwise be served as a raw token forever
    instead of failing."""
    assert jurisdiction in WORK_AUTH_JURISDICTION_WORDS
    assert WORK_AUTH_JURISDICTION_WORDS[jurisdiction] != jurisdiction


def test_a_work_auth_status_outside_the_catalog_is_refused_not_copied(
    live: Live, engine: Engine
) -> None:
    """Out-of-catalog is a failure, never a new bucket. Passing the unknown token through would
    put it on the clipboard, which is exactly what the words mapping exists to prevent; answering
    with a blank would hide a corrupt profile row behind an empty form field."""
    facts = Facts(work_authorization=WorkAuthFact(status="not_a_catalog_status"))
    with engine.begin() as conn:
        _profile(conn, facts=facts, policy=Policy())

    response = call(live, "/api/answers", bearer=live.token)

    assert response.status == 422, response.body[:400]
    assert response.json()["issue"] == "unknown_work_auth_status"
    # `AnswersViolation` carries no VALUE by construction; the field is named, its content is not.
    assert b"not_a_catalog_status" not in response.body


def test_the_favicon_is_served_and_the_ico_request_is_not_a_404(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page load asked for `/favicon.ico` and got a 404 in the console. The bundle carries
    `favicon.svg` (Vite copies `public/` to the static root), which is served here; `.ico` is what
    a browser asks for unprompted and is answered without content rather than refused.

    `static_root` is redirected because the favicon is added to the bundle by the client half of
    this change, and the bundle is rebuilt once after both land.
    """
    bundle = tmp_path / "bundle"
    (bundle / "assets").mkdir(parents=True)
    (bundle / "favicon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', "utf-8")
    monkeypatch.setattr(server_mod, "static_root", lambda: bundle)

    svg = call(live, "/favicon.svg", bearer=None)
    assert svg.status == 200
    assert svg.headers["content-type"] == "image/svg+xml"
    assert svg.body.startswith(b"<svg")

    ico = call(live, "/favicon.ico", bearer=None)
    assert ico.status != 404, ico.body[:200]

    # The control: the closed asset-name rule is untouched, so widening it is not what made the
    # two requests above succeed.
    assert call(live, "/assets/../../etc/passwd", bearer=None).status == 404


def test_the_queue_payload_carries_the_fields_the_client_halves_are_built_against(
    live: Live, engine: Engine
) -> None:
    """`counts.closed`, `meta.reveal_supported` and `row.why` were audited as already emitted and
    are asserted here as ONE statement about a default payload, so the client halves that consume
    them are not built against a field that only exists in a special-cased test."""
    with engine.begin() as conn:
        _deliver(conn, "one")

    payload = call(live, "/api/queue", bearer=live.token).json()

    assert payload["counts"]["closed"] == 0
    assert payload["meta"]["reveal_supported"] is True
    assert "why" in payload["rows"][0]


def test_a_rows_provider_is_the_company_row_and_not_the_apply_urls_host(
    live: Live, engine: Engine
) -> None:
    """`provider` is the ATS the posting SITS ON, carried from `companies.provider`.

    The lane row below is seeded with an apply URL on an ATS vendor's own host — which is what
    the job-apps lane really writes — so a `provider` derived from the URL would report
    `greenhouse` for it. The `classify_host` control states that the host really does read as
    `ats`, so the payload's `jobapps` is attributable to the company row and nothing else.

    The DETAIL payload is asserted in the same test because it serializes through `_row_json`:
    that is what makes one field emitted once rather than twice, and the assertion is what
    keeps it that way.
    """
    with engine.begin() as conn:
        lane, _ = _deliver(
            conn, "lane", provider="jobapps", url="https://boards.greenhouse.io/acme/jobs/1"
        )

    row = call(live, "/api/queue", bearer=live.token).json()["rows"][0]
    assert classify_host(row["apply_url"]) == "ats"
    assert row["provider"] == "jobapps"

    detail = call(live, f"/api/queue/{lane}", bearer=live.token).json()
    assert detail["row"]["provider"] == "jobapps"


def test_a_semicolon_joined_location_entry_is_split_into_places(tmp_path: Path) -> None:
    """The live store holds one "A; B; C" entry beside "A", "B", "C": the primary must be a place,
    never the joined dump, and the split entries de-duplicate against the plain ones."""
    from boardwatch.delivery.api import _unique_locations

    joined = "Austin, Texas, United States; Bozeman, Montana, United States; Free Solo"
    assert _unique_locations(
        [joined, "Austin, Texas, United States", "bozeman, montana, united states"]
    ) == [
        "Austin, Texas, United States",
        "Bozeman, Montana, United States",
        "Free Solo",
    ]


# ----------------------------------------------------------------------------------- follow-up


def test_a_follow_up_date_is_set_read_back_on_the_row_and_the_detail_and_cleared(
    live: Live, engine: Engine
) -> None:
    """The whole round trip in one test, on this module's standing rule: a route that answered
    `null` for everything would pass a "clearing works" test on its own."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")

    before = call(live, "/api/queue", bearer=live.token).json()
    assert before["rows"][0]["follow_up"] is None

    set_ = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": "2026-09-20"},
    )
    assert set_.status == 200, set_.body[:200]
    assert set_.json() == {"outcome": "follow_up_set", "follow_up": "2026-09-20"}

    after = call(live, "/api/queue", bearer=live.token).json()
    assert [row["follow_up"] for row in after["rows"]] == ["2026-09-20"]
    detail = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()
    assert detail["row"]["follow_up"] == "2026-09-20"
    # A note, not a disposition: the lead is still in the lane it was in, and no other dimension
    # moved. This is what makes follow-up NOT a fourth kind of skip.
    assert [row["posting_id"] for row in after["rows"]] == [posting_id]
    assert after["counts"]["skipped"] == 0
    assert after["counts"]["reported"] == 0
    assert after["counts"]["applied_ever"] == 0

    cleared = call(
        live, f"/api/queue/{posting_id}/unfollowup", method="POST", bearer=live.token
    )
    assert cleared.status == 200, cleared.body[:200]
    assert cleared.json() == {"outcome": "follow_up_cleared", "follow_up": None}
    back = call(live, "/api/queue", bearer=live.token).json()
    assert [row["follow_up"] for row in back["rows"]] == [None]
    assert [row["posting_id"] for row in back["rows"]] == [posting_id]


def test_a_follow_up_survives_the_lead_being_marked_applied(live: Live, engine: Engine) -> None:
    """The reason the feature exists: an applied lead is exactly the one the owner follows up on.

    Counted through the STORE rather than through the queue payload that would have claimed it —
    an applied lead is no longer a row, so the payload cannot answer this question at all.
    """
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")

    call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": "2026-09-20"},
    )
    applied = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert applied.status == 200, applied.body[:200]

    page = call(live, "/api/queue", bearer=live.token).json()
    assert page["rows"] == []
    assert page["counts"]["applied_ever"] == 1
    with engine.connect() as conn:
        assert followup_job_dates(conn) == {job_id: "2026-09-20"}
    # And the detail still serves it, which is the only surface that can still show it.
    detail = call(live, f"/api/queue/{posting_id}", bearer=live.token).json()
    assert detail["row"]["follow_up"] == "2026-09-20"


def test_setting_a_follow_up_moves_no_folder(
    live: Live, engine: Engine, ctx: ApiContext
) -> None:
    """A follow-up is a note ON a lead. Skip and report each drain a folder; this must not, and
    the filesystem is what says so rather than the response that claimed it."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    with engine.connect() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    standing = _queue_folders(ctx.queue_root)
    assert len(standing) == 1, "a folder has to exist or a no-move assertion is unfalsifiable"

    call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": "2026-09-20"},
    )

    assert _queue_folders(ctx.queue_root) == standing
    for drain in DRAIN_DIRS:
        assert _queue_folders(ctx.queue_root / drain) == []


@pytest.mark.parametrize(
    "body",
    [
        {"date": "tomorrow"},           # prose
        {"date": "2026-13-01"},         # out of range
        {"date": "2026-09-20T09:00"},   # an instant, not a date
        {"date": "20/09/2026"},         # a different notation
        {"date": ""},                   # empty: clearing is its own route
        {"date": None},                 # null: clearing is its own route
        {"date": 20260920},             # a number
        {"when": "2026-09-20"},         # the wrong key
        {},                             # no key at all
    ],
)
def test_a_malformed_follow_up_date_is_refused_with_a_named_reason(
    live: Live, engine: Engine, body: Any
) -> None:
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")

    refused = call(
        live, f"/api/queue/{posting_id}/followup", method="POST", bearer=live.token, body=body
    )

    assert refused.status == 400, refused.body[:200]
    assert refused.json()["error"] == FOLLOWUP_DATE_REASON
    # Nothing was written. A parser that refuses AFTER writing is the failure worth naming.
    with engine.connect() as conn:
        assert followup_job_dates(conn) == {}
    # The paired success, in the same test: a route that answered 400 to everything would pass
    # every case above on its own.
    ok = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": "2026-09-20"},
    )
    assert ok.status == 200, ok.body[:200]
    with engine.connect() as conn:
        assert followup_job_dates(conn) == {job_id: "2026-09-20"}


def test_a_follow_up_more_than_a_year_out_is_refused_as_a_fat_finger(
    live: Live, engine: Engine
) -> None:
    """A mistyped year is the realistic slip — `2036` for `2026` — and it would park a lead's
    follow-up a decade away where nothing would ever surface it again. 366 days is the bound, so
    "this time next year" on a leap year is still accepted."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    today = local_today()

    too_far = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today + timedelta(days=367)).isoformat()},
    )
    assert too_far.status == 400, too_far.body[:200]
    assert too_far.json()["error"] == FOLLOWUP_RANGE_REASON

    edge = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today + timedelta(days=366)).isoformat()},
    )
    assert edge.status == 200, edge.body[:200]


def test_a_follow_up_more_than_a_year_in_the_PAST_is_refused_in_the_same_words(
    live: Live, engine: Engine
) -> None:
    """The guard is two-sided because the slip is: a mistyped year lands in the past as readily as
    in the future (`2016` for `2026`), and the date input's own segment order makes `0202-09-20` a
    value the keyboard walks through on the way to `2026-09-20`. A date that far back is `<= today`,
    so it would render as "follow-up due 0202-09-20" and count in `follow_up_due` forever.

    A RECENT past date is still accepted: overdue is a real state and the count exists to surface
    it."""
    with engine.begin() as conn:
        posting_id, job_id = _deliver(conn, "one")
    today = local_today()

    too_old = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today - timedelta(days=367)).isoformat()},
    )
    assert too_old.status == 400, too_old.body[:200]
    # The SAME named reason in both directions: one guard, one sentence to reword.
    assert too_old.json()["error"] == FOLLOWUP_RANGE_REASON
    with engine.connect() as conn:
        assert followup_job_dates(conn) == {}

    overdue = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today - timedelta(days=3)).isoformat()},
    )
    assert overdue.status == 200, overdue.body[:200]
    edge = call(
        live,
        f"/api/queue/{posting_id}/followup",
        method="POST",
        bearer=live.token,
        body={"date": (today - timedelta(days=366)).isoformat()},
    )
    assert edge.status == 200, edge.body[:200]
    with engine.connect() as conn:
        assert followup_job_dates(conn) == {job_id: (today - timedelta(days=366)).isoformat()}


def test_the_follow_up_due_count_is_dates_up_to_today_and_no_further(
    live: Live, engine: Engine
) -> None:
    """`follow_up_due` is "what is due", so it is `<= today` and never `== today`: a date that
    slipped past unread is the one the owner most needs counted."""
    with engine.begin() as conn:
        overdue, _ = _deliver(conn, "overdue")
        today_row, _ = _deliver(conn, "today")
        later, _ = _deliver(conn, "later")
    today = local_today()
    for posting_id, on in (
        (overdue, today - timedelta(days=3)),
        (today_row, today),
        (later, today + timedelta(days=1)),
    ):
        answer = call(
            live,
            f"/api/queue/{posting_id}/followup",
            method="POST",
            bearer=live.token,
            body={"date": on.isoformat()},
        )
        assert answer.status == 200, answer.body[:200]

    counts = call(live, "/api/queue", bearer=live.token).json()["counts"]

    # Two of three: the overdue one and today's. Tomorrow's is pinned but not due.
    assert counts["follow_up_due"] == 2
    assert counts["in_queue"] == 3


@pytest.mark.skipif(
    not hasattr(time, "tzset"),
    reason="`time.tzset()` is POSIX-only, and on Windows the TZ environment variable cannot "
    "retune the C library's zone, so the two-zone harness below cannot be built at all. "
    "`local_today()` itself is platform-neutral -- what is skipped here is the APPARATUS, "
    "not the behaviour it pins.",
)
def test_local_today_is_the_servers_own_zone_and_never_utc() -> None:
    """The date a follow-up is written in is the one on the owner's wall calendar.

    UTC+14 and UTC-12 are 26 hours apart, so their local dates ALWAYS differ — which is exactly
    what `utcnow().date()` cannot produce, since it answers the same date in both. That is the
    assertion: a UTC implementation makes these two equal.
    """
    original = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "Pacific/Kiritimati"  # UTC+14
        time.tzset()
        ahead = local_today()
        os.environ["TZ"] = "Etc/GMT+12"  # UTC-12
        time.tzset()
        behind = local_today()
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()

    assert ahead != behind
    assert 1 <= (ahead - behind).days <= 2


@pytest.mark.parametrize("same_job", [False, True])
@pytest.mark.parametrize("kind,incremental", [("maintenance", False), ("scan", False), ("scan", True), ("delivery", True)])
def test_non_daily_work_cannot_replace_last_delivery(
    live: Live, engine: Engine, kind: str, incremental: bool, same_job: bool,
) -> None:
    from boardwatch.store.queries import finish_run, insert_run
    with engine.begin() as conn:
        daily = _run(conn)
        _, job_id = _deliver(conn, "daily", run_id=daily)
    other = insert_run(engine, kind=kind, incremental=incremental)
    with engine.begin() as conn:
        _deliver(conn, "standalone-render", run_id=other, job_id=job_id if same_job else None)
    finish_run(engine, other)
    counts = call(live, "/api/queue", bearer=live.token).json()["counts"]
    assert counts["delivered_last_run"] == 1
    assert counts["last_run_finished"] == NOW.replace(tzinfo=UTC).isoformat()
    by_id = {r["id"]: r for r in call(live, "/api/runs", bearer=live.token).json()["runs"]}
    assert by_id[daily]["kind"] == "delivery"
    assert by_id[other]["kind"] == kind
    assert by_id[other]["incremental"] is incremental
    assert by_id[other]["leads"] == 1  # retained artifact count, not a daily-delivery claim


def test_zero_delivery_remains_the_last_delivery(live: Live, engine: Engine) -> None:
    from boardwatch.store.queries import finish_run, insert_run
    with engine.begin() as conn:
        older = _run(conn)
        _deliver(conn, "older-delivery", run_id=older)
    latest = insert_run(engine, kind="delivery")
    finish_run(engine, latest)
    counts = call(live, "/api/queue", bearer=live.token).json()["counts"]
    assert counts["delivered_last_run"] == 0
    with engine.connect() as conn:
        finished = conn.execute(select(runs.c.finished_at).where(runs.c.id == latest)).scalar_one()
    assert counts["last_run_finished"] == finished.replace(tzinfo=UTC).isoformat()


def test_untagged_or_running_work_is_not_assumed_daily(live: Live, engine: Engine) -> None:
    from boardwatch.store.queries import insert_run
    with engine.begin() as conn:
        legacy = int(conn.execute(insert(runs).values(started_at=NOW, finished_at=NOW)).inserted_primary_key[0])
    running = insert_run(engine, kind="delivery")
    counts = call(live, "/api/queue", bearer=live.token).json()["counts"]
    assert counts["last_run_finished"] is None and counts["delivered_last_run"] == 0
    by_id = {r["id"]: r for r in call(live, "/api/runs", bearer=live.token).json()["runs"]}
    assert by_id[legacy]["kind"] == "unknown"
    assert by_id[running]["kind"] == "delivery" and by_id[running]["finished"] is None


def test_companions_are_served_from_the_data_dir(live: Live, ctx: ApiContext) -> None:
    """T294: `/api/companions` reads `<data_dir>/companions/*.json`; a bad file reads as failed."""
    assert call(live, "/api/companions", bearer=live.token).json() == {"companions": []}
    folder = ctx.settings.data_dir / "companions"
    folder.mkdir(parents=True)
    (folder / "planner.json").write_text("{", encoding="utf-8")

    (got,) = call(live, "/api/companions", bearer=live.token).json()["companions"]
    assert (got["name"], got["state"]) == ("planner", "failed")
    assert call(live, "/api/companions").status == 401


def test_run_status_is_served_from_the_data_dir(live: Live, ctx: ApiContext) -> None:
    """T287: `/api/run-status` reads `<data_dir>/run-status.json`, with whether its run is alive."""
    from boardwatch.pipeline.run_status import RunStatus, run_status_path

    assert call(live, "/api/run-status", bearer=live.token).json() == {"run_status": None}
    status = RunStatus(ctx.settings.data_dir)
    status.begin()
    status.set_run(9)
    got = call(live, "/api/run-status", bearer=live.token).json()["run_status"]
    assert (got["run_id"], got["state"], got["alive"]) == (9, "running", True)
    run_status_path(ctx.settings.data_dir).write_text("{", encoding="utf-8")
    assert "unreadable" in call(live, "/api/run-status", bearer=live.token).json()["run_status"]
    assert call(live, "/api/run-status").status == 401


def test_lead_aging_is_served_read_only(live: Live, engine: Engine) -> None:
    """T298: `/api/lead-aging` counts each delivered lead once."""
    with engine.begin() as conn:
        _deliver(conn, "aging", judge=False)
    got = call(live, "/api/lead-aging", bearer=live.token).json()
    assert (got["leads"], got["still_waiting"]) == (1, 1)


SECRET_ANSWER = "ZZ-private-answer-text-9f3"
SECRET_NOTE = "ZZ-private-note-text-4c1"


def _store_form(conn: Connection, posting_id: int, labels: list[str]) -> None:
    version = int(
        conn.execute(
            select(posting_versions.c.id).where(posting_versions.c.posting_id == posting_id)
        ).scalar_one()
    )
    conn.execute(
        insert(posting_form_questions).values(
            posting_version_id=version,
            questions_json=[{"label": x, "description": None, "options": []} for x in labels],
            fetched_at=NOW,
        )
    )


def test_form_questions_say_whether_an_answer_exists_and_never_send_it(
    live: Live, engine: Engine, tmp_path: Path
) -> None:
    """T312: the answered flag comes from `answers.yaml`, and the answer and note never travel.

    The answers file is the owner's, so the secrets below are in it and must be absent from every
    byte of the response, while the question they answer is marked answered.
    """
    with engine.begin() as conn:
        posting, _ = _deliver(conn, "forms")
        _store_form(conn, posting, ["Are you authorized?", "Desired salary?"])
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "answers.yaml").write_text(
        "questions:\n"
        f"  - q: 'Are you  AUTHORIZED?'\n    a: {SECRET_ANSWER}\n    note: {SECRET_NOTE}\n",
        "utf-8",
    )

    response = call(live, "/api/form-questions", bearer=live.token)

    assert response.status == 200, response.body[:400]
    assert SECRET_ANSWER.encode() not in response.body
    assert SECRET_NOTE.encode() not in response.body
    got = response.json()
    assert got["forms"]["eligible"] == 1
    assert got["answers_readable"] is True
    # Unanswered first.
    assert got["questions"] == [
        {"question": "Desired salary?", "count": 1, "answered": False},
        {"question": "Are you authorized?", "count": 1, "answered": True},
    ]
    assert call(live, "/api/form-questions").status == 401


def test_form_questions_with_an_unreadable_answers_file_claim_neither_state(
    live: Live, engine: Engine, tmp_path: Path
) -> None:
    with engine.begin() as conn:
        posting, _ = _deliver(conn, "forms-bad")
        _store_form(conn, posting, ["Desired salary?"])
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "answers.yaml").write_text("questions: [not a mapping]\n", "utf-8")

    got = call(live, "/api/form-questions", bearer=live.token).json()

    assert got["answers_readable"] is False
    assert got["questions"] == [{"question": "Desired salary?", "count": 1, "answered": None}]


def test_posting_lifetime_is_served_read_only(live: Live, engine: Engine) -> None:
    """T307: `/api/posting-lifetime` answers from the event log and needs the bearer."""
    with engine.begin() as conn:
        posting, _ = _deliver(conn, "lifetime", judge=False)
        run = int(conn.execute(insert(runs).values(started_at=NOW, finished_at=NOW)).inserted_primary_key[0])
        conn.execute(
            insert(posting_events).values(posting_id=posting, kind="new", run_id=run, created_at=NOW)
        )
    got = call(live, "/api/posting-lifetime", bearer=live.token).json()
    # One posting that never closed: counted so, and no median (null, never 0).
    assert got["never_closed"] == 1
    assert got["closed"] == {"count": 0, "median_days": None, "p90_days": None}
    assert got["urgent"] is None
    assert call(live, "/api/posting-lifetime").status == 401


def test_build_economics_joins_each_nightly_run_to_its_tailor_stage(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    """T310: per-run builds from `artifacts`, tailor seconds from the funnel, CLI rows left out."""
    with engine.begin() as conn:
        timed = _timed_run(conn, minutes=30, new_count=1)
        untimed = _timed_run(conn, minutes=30, new_count=2)
        idle = _timed_run(conn, minutes=30, new_count=3)
        for key in ("e1", "e2", "e3"):
            _deliver(conn, f"econ-{key}", run_id=timed, judge=False)
        _deliver(conn, "econ-stub", run_id=timed, judge=False)
        conn.execute(
            update(artifacts)
            .where(artifacts.c.run_id == timed, artifacts.c.uri.like("%econ-stub%"))
            .values(meta_json={"pending_tailor": True, "pdf_uri": None})
        )
        _deliver(conn, "econ-untimed", run_id=untimed, judge=False)
    maintenance = insert_run(engine, kind="maintenance")
    with engine.begin() as conn:
        conn.execute(
            update(runs).where(runs.c.id == maintenance).values(finished_at=NOW, status="ok")
        )
        _deliver(conn, "econ-cli", run_id=maintenance, judge=False)
    # 90 s over the 3 rendered résumés (the stub is not a build): 30 s each, on average.
    _write_funnel(ctx, timed, {"stage_durations": [{"name": "tailor", "seconds": 90}]}, day="d1")
    # Timed, but nothing built that run: no average, not a division by zero.
    _write_funnel(ctx, idle, {"stage_durations": [{"name": "tailor", "seconds": 40}]}, day="d1")

    got = call(live, "/api/build-economics", bearer=live.token).json()

    assert [row["id"] for row in got["runs"]] == [idle, untimed, timed]  # newest first
    by_id = {row["id"]: row for row in got["runs"]}
    assert (by_id[timed]["built"], by_id[timed]["not_rendered"]) == (3, 1)
    assert (by_id[timed]["tailor_seconds"], by_id[timed]["seconds_per_resume"]) == (90.0, 30.0)
    assert (by_id[untimed]["built"], by_id[untimed]["tailor_seconds"]) == (1, None)
    assert by_id[untimed]["seconds_per_resume"] is None
    assert (by_id[idle]["built"], by_id[idle]["tailor_seconds"]) == (0, 40.0)
    assert by_id[idle]["seconds_per_resume"] is None
    assert call(live, "/api/build-economics").status == 401



def test_withdrawals_are_served_with_their_reason_and_need_the_token(
    live: Live, engine: Engine
) -> None:
    """T311 follow-up: the panel's own test mocks the client, so this goes through the route.
    Applied at NOW, withdrawn 2 days later with a note: one row, "after_applying", 2.0 days."""
    with engine.begin() as conn:
        _, job = _deliver(conn, "withdrawn-route", judge=False)
        app = int(
            conn.execute(
                insert(applications).values(
                    job_id=job,
                    attempt_no=1,
                    status="withdrawn",
                    created_at=NOW,
                    updated_at=NOW,
                    submitted_at=NOW,
                )
            ).inserted_primary_key[0]
        )
        for kind, frm, to, at, note in (
            ("created", None, "applied", NOW, None),
            ("status_change", "applied", "withdrawn", NOW + timedelta(days=2), "role filled"),
        ):
            conn.execute(
                insert(application_events).values(
                    application_id=app,
                    event_type=kind,
                    from_status=frm,
                    to_status=to,
                    occurred_at=at,
                    recorded_at=at,
                    source="user",
                    note=note,
                )
            )

    got = call(live, "/api/withdrawals", bearer=live.token).json()["withdrawals"]

    assert [(w["application_id"], w["kind"], w["days_after_applying"], w["note"]) for w in got] == [
        (app, "after_applying", 2.0, "role filled")
    ]
    assert call(live, "/api/withdrawals").status == 401

def test_store_hygiene_is_served_read_only(live: Live, engine: Engine) -> None:
    """T313: `/api/store-hygiene` reports the store file and needs the bearer."""
    with engine.begin() as conn:
        _deliver(conn, "hygiene", judge=False)
    got = call(live, "/api/store-hygiene", bearer=live.token).json()
    # Nothing quarantined: zero held, no oldest age (null, never 0), no stall.
    assert (got["quarantine"]["held"], got["quarantine"]["oldest_held_days"]) == (0, None)
    assert got["quarantine"]["stalled"] is False
    assert got["grouping"]["postings_approx"] == 1
    assert got["store"]["db_bytes"] > 0
    assert got["store"]["growth_recorded"] is False
    # The delivered run has no funnel file: it is listed with no size and no growth, not as 0.
    assert [(r["db_bytes"], r["growth_bytes"]) for r in got["store"]["series"]] == [(None, None)]
    assert call(live, "/api/store-hygiene").status == 401


def test_store_hygiene_shows_growth_from_the_recorded_funnels(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    """T317. Three nightly runs: 1000 and 1750 bytes recorded, then a run from before the field.
    Growth is 750 for the second, and none (not 0) for the first and the third."""
    with engine.begin() as conn:
        first, second, third = (_timed_run(conn, minutes=m, new_count=1) for m in (10, 12, 14))
    _write_funnel(ctx, first, {"store_size": {"db_bytes": 1000, "wal_bytes": 0}}, day="2026-08-25")
    _write_funnel(ctx, second, {"store_size": {"db_bytes": 1750, "wal_bytes": 8}}, day="2026-08-26")
    _write_funnel(ctx, third, {"stages": []}, day="2026-08-27")

    store = call(live, "/api/store-hygiene", bearer=live.token).json()["store"]

    assert store["growth_recorded"] is True
    assert [(r["run_id"], r["db_bytes"], r["growth_bytes"]) for r in store["series"]] == [
        (first, 1000, None),
        (second, 1750, 750),
        (third, None, None),
    ]


def test_jd_changes_is_served_read_only(live: Live, engine: Engine) -> None:
    """T309: `/api/jd-changes` answers from versions and applications and needs the bearer."""
    with engine.begin() as conn:
        _deliver(conn, "jdchange", judge=False)
    got = call(live, "/api/jd-changes", bearer=live.token).json()
    # One tailored résumé, built from the posting's only version: nothing changed after it.
    assert got["built"] == {"checked": 1, "stale": 0, "rows": []}
    assert got["applied"]["changed"] == 0
    assert call(live, "/api/jd-changes").status == 401


def test_posting_diff_is_served_read_only(live: Live, engine: Engine) -> None:
    """T316: `/api/postings/<id>/diff` diffs two versions of THAT posting; else 404, bad query 400."""
    with engine.begin() as conn:
        posting, _ = _deliver(conn, "diff-a", body="alpha\nbeta\ngamma")
        other, _ = _deliver(conn, "diff-b", body="elsewhere")
        first = int(
            conn.execute(
                select(posting_versions.c.id).where(posting_versions.c.posting_id == posting)
            ).scalar_one()
        )
        foreign = int(
            conn.execute(
                select(posting_versions.c.id).where(posting_versions.c.posting_id == other)
            ).scalar_one()
        )
        revised = int(
            conn.execute(
                insert(posting_versions).values(
                    posting_id=posting,
                    content_hash="v-diff-a2",
                    body_text="alpha\nBETA\ngamma",
                    captured_at=NOW + timedelta(days=1),
                    capture_reason="revised",
                )
            ).inserted_primary_key[0]
        )
    base = f"/api/postings/{posting}/diff"
    got = call(live, f"{base}?from={first}&to={revised}", bearer=live.token).json()
    assert (got["posting_id"], got["from"], got["to"]) == (posting, first, revised)
    assert [(x["kind"], x["text"]) for x in got["lines"]] == [
        ("hunk", "@@ -1,3 +1,3 @@"),
        ("same", "alpha"),
        ("del", "beta"),
        ("add", "BETA"),
        ("same", "gamma"),
    ]
    # A version of a different posting is not comparable, even though it exists.
    assert call(live, f"{base}?from={first}&to={foreign}", bearer=live.token).status == 404
    assert call(live, f"{base}?from={first}&to=999999", bearer=live.token).status == 404
    assert call(live, f"/api/postings/999999/diff?from={first}&to={revised}", bearer=live.token).status == 404
    for bad in ("", f"?from={first}", f"?to={first}", f"?from=x&to={first}", f"?from=-1&to={first}",
                f"?from={first}&from={first}&to={revised}", f"?from={first}&to="):
        assert call(live, base + bad, bearer=live.token).status == 400, bad
    assert call(live, f"{base}?from={first}&to={revised}").status == 401


def test_company_hiring_is_served_read_only(live: Live, engine: Engine) -> None:
    """T308: `/api/company-hiring` counts eligible under the live identity and needs the bearer."""
    chq._memo = None
    with engine.begin() as conn:
        run = int(conn.execute(insert(runs).values(started_at=NOW, finished_at=NOW)).inserted_primary_key[0])
        for key, body in (("hire-ok", JD_ELIGIBLE), ("hire-abstain", JD_UNCERTAIN)):
            posting, _ = _deliver(conn, key, body=body)
            conn.execute(
                insert(posting_events).values(
                    posting_id=posting, kind="new", run_id=run, created_at=utcnow()
                )
            )
    got = call(live, "/api/company-hiring", bearer=live.token).json()
    assert got["eligible_known"] is True
    # Two companies, one new posting each; only the first reads `eligible`. The abstain is not
    # counted as eligible, and nothing here counts it as ineligible.
    assert (got["new"], got["eligible"]) == (2, 1)
    by_name = {r["company"]: r for r in got["rows"]}
    assert by_name["Acme hire-ok"]["eligible"] == 1
    assert by_name["Acme hire-abstain"]["eligible"] == 0
    assert got["rows"][0]["company"] == "Acme hire-ok"
    assert call(live, "/api/company-hiring").status == 401



def test_gaps_is_served_with_its_comparison_and_refuses_a_bad_window(live: Live) -> None:
    """T384: `/api/gaps?days=` serves `gaps_panel_payload`, needs the bearer, and takes exactly
    one whole number of days from 1 to `GAPS_MAX_DAYS`."""
    got = call(live, "/api/gaps?days=14", bearer=live.token).json()
    assert got["window_days"] == 14
    assert set(got["comparison"]) == {"since", "leads", "measured", "comparable", "rising"}
    assert call(live, f"/api/gaps?days={GAPS_MAX_DAYS}", bearer=live.token).status == 200
    for bad in ("", "?days=", "?days=0", f"?days={GAPS_MAX_DAYS + 1}", "?days=x", "?days=-1",
                "?days=1&days=2", "?days=%C2%B9"):
        assert call(live, "/api/gaps" + bad, bearer=live.token).status == 400, bad
    assert call(live, "/api/gaps?days=30").status == 401


# --------------------------------------------------------- a store behind the code (T325)

#: The revision before `runs.incremental` arrived: a store a `git pull` has left behind its code.
BEHIND_REVISION = "p_dead_boards"


@pytest.fixture()
def behind_store(tmp_path: Path) -> Path:
    """A store migrated only to `BEHIND_REVISION`, built by the real migration chain."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(store_db.__file__).parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{data_dir / DB_FILENAME}")
    command.upgrade(cfg, BEHIND_REVISION)
    probe = sqlite3.connect(str(data_dir / DB_FILENAME))
    try:
        columns = {row[1] for row in probe.execute("PRAGMA table_info(runs)")}
    finally:
        probe.close()
    # The premise: the code selects a column this store does not have.
    assert "incremental" not in columns
    return data_dir


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/queue"),
        ("GET", "/api/queue/1"),
        ("GET", "/api/applied"),
        ("GET", "/api/runs"),
        ("GET", "/api/rejected"),
        ("GET", "/api/answers"),
        ("GET", "/api/pdf/1"),
        ("POST", "/api/queue/1/skipped"),
    ],
)
def test_a_store_behind_the_code_is_answered_by_name_not_with_a_dropped_connection(
    ctx: ApiContext, behind_store: Path, method: str, path: str
) -> None:
    """After a pull that carries a migration the viewer reads a store the next run has not
    upgraded. It never migrates (D-279), so it must say so: `/api/queue` used to die on
    `no such column: runs.incremental` and the browser saw a reset connection."""
    with serving(ctx) as live:
        got = call(live, path, method=method, bearer=live.token)
    assert got.status == 503, got.body[:300]
    body = got.json()
    assert body["store_needs_migration"] is True
    assert body["db_revision"] == BEHIND_REVISION
    assert body["code_revision"] == schema_revision()
    assert "boardwatch run" in body["error"]


def test_the_version_route_flags_a_store_behind_the_code_until_it_is_migrated(
    ctx: ApiContext, behind_store: Path
) -> None:
    """The page's banner reads this flag. Paired with the migrated store, which answers the same
    routes 200 and clears the flag: a server that flagged everything would pass the first half."""
    with serving(ctx) as live:
        assert call(live, "/api/version", bearer=live.token).json()["store_needs_migration"] is True
        assert call(live, "/api/queue", bearer=live.token).status == 503
        engine = get_engine(behind_store)
        try:
            ensure_schema(engine)
        finally:
            engine.dispose()
        assert call(live, "/api/version", bearer=live.token).json()["store_needs_migration"] is False
        assert call(live, "/api/queue", bearer=live.token).status == 200
        assert call(live, "/api/version", bearer=None).status == 401


def test_only_a_store_older_than_the_code_is_called_behind(
    ctx: ApiContext, engine: Engine, tmp_path: Path
) -> None:
    """A store stamped by a NEWER checkout (D-279's mirror) is not this viewer's to upgrade, and a
    store with no revision at all has had nothing applied."""
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'p_from_a_newer_checkout'"))
    with serving(ctx) as live:
        assert call(live, "/api/version", bearer=live.token).json()["store_needs_migration"] is False
        assert call(live, "/api/queue", bearer=live.token).status == 200
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE alembic_version"))
    with serving(ctx) as live:
        got = call(live, "/api/queue", bearer=live.token)
    assert got.status == 503
    assert got.json()["db_revision"] is None


def test_a_locked_current_store_answers_busy_not_needs_migration(
    ctx: ApiContext, engine: Engine, tmp_path: Path
) -> None:
    """A REAL exclusive lock on a CURRENT store: the schema probe takes the busy path.

    The read probe runs under `READ_BUSY_TIMEOUT_MS` (500 ms), so the lock fails it fast;
    the handler maps the locked `OperationalError` to 503 "the store is busy; try again",
    and `/api/version` reports no migration need. Mutation watched failing: the old probe
    read the lock as a missing revision and answered `store_needs_migration: true`.
    """
    db_path = tmp_path / "data" / DB_FILENAME
    engine.dispose()  # a pooled connection would refuse the locker's BEGIN EXCLUSIVE
    locker = sqlite3.connect(db_path)
    locker.execute("PRAGMA locking_mode=EXCLUSIVE")
    locker.execute("BEGIN EXCLUSIVE")
    locker.execute("UPDATE alembic_version SET version_num = version_num")
    try:
        with serving(ctx) as live:
            got = call(live, "/api/queue", bearer=live.token)
            version = call(live, "/api/version", bearer=live.token)
    finally:
        locker.rollback()
        locker.close()
    assert got.status == 503, got.body[:300]
    assert got.json() == {"error": "the store is busy; try again"}
    assert version.status == 200
    assert version.json()["store_needs_migration"] is False
    # The control: released, the same store serves.
    with serving(ctx) as live:
        assert call(live, "/api/queue", bearer=live.token).status == 200


def test_the_viewer_judges_the_store_against_the_code_it_started_with(
    ctx: ApiContext, behind_store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer started before a pull keeps serving the old Python, which reads the old store
    fine; the migrations a pull since put on disk are not its code. Comparing against the disk now
    would refuse a working viewer."""
    chain = store_db.schema_chain()
    older_code = chain[chain.index(BEHIND_REVISION) :]
    with ExitStack() as stack:
        with monkeypatch.context() as older:
            older.setattr(server_mod, "schema_chain", lambda: older_code)
            live = stack.enter_context(serving(ctx))
        # The patch is gone, as the pull is: the running server keeps the chain it started with.
        assert store_db.schema_chain() == chain
        assert call(live, "/api/version", bearer=live.token).json()["store_needs_migration"] is False


def _found(conn: Connection, posting_id: int, days: float, posted: int | None = None) -> None:
    now = utcnow()
    conn.execute(update(postings).where(postings.c.id == posting_id).values(
        first_seen_at=now - timedelta(days=days),
        posted_at=None if posted is None else now - timedelta(days=posted),
    ))


def test_the_jobs_of_the_last_three_days_open_the_page(live: Live, engine: Engine) -> None:
    """T489. The new-grad title outranks the plain one by tier, and here it is the oldest job. A job
    found today that was posted long ago follows the other new ones. The older jobs are one part,
    best match first: 60 days old goes before 4 days old there."""
    with engine.begin() as conn:
        grad, _ = _deliver(conn, "grad", title="Software Engineer, New Grad")
        week, _ = _deliver(conn, "week")
        plain, _ = _deliver(conn, "plain")
        late, _ = _deliver(conn, "late", title="Software Engineer, New Grad")
        conn.execute(update(profile).values(target_seniority_band="entry"))
        _found(conn, grad, 60)
        _found(conn, week, 4)
        _found(conn, plain, 2)
        _found(conn, late, 0, posted=200)
    rows = call(live, "/api/queue", bearer=live.token).json()["rows"]
    assert [row["posting_id"] for row in rows] == [plain, late, grad, week]


def test_the_older_jobs_are_the_cleared_ones_no_run_delivered(
    live: Live, ctx: ApiContext, engine: Engine
) -> None:
    """T489. The stored list says which jobs wait and in what order, the store which still do."""
    assert call(live, "/api/waiting", bearer=live.token).json() == {
        "available": False, "run_id": None, "rows": [],
    }
    with engine.begin() as conn:
        ids = {
            key: _deliver(conn, key)
            for key in ("second", "first", "recent", "delivered", "closed", "applied", "skipped")
        }
        for key, (posting_id, _) in ids.items():
            _found(conn, posting_id, 20 if key == "recent" else 45, posted=50)
        conn.execute(insert(job_dispositions).values(
            job_id=ids["delivered"][1], disposition="built", reason="lead_built", policy_version="t",
            first_decided_at=NOW, decided_at=NOW,
        ))
        conn.execute(update(postings).where(postings.c.id == ids["closed"][0])
                     .values(status="closed", closed_at=NOW))
        mark_job_skipped(conn, job_id=ids["skipped"][1], at=NOW)
    assert call(live, f"/api/queue/{ids['applied'][0]}/applied", method="POST",
                bearer=live.token).status == 200
    day = ctx.out_root / "2026-12-23"
    day.mkdir()
    order = ["first", "recent", "delivered", "closed", "applied", "skipped", "second"]
    (day / "waiting-9.json").write_text(json.dumps({"posting_ids": [ids["first"][0]]}))
    (day / "waiting-10.json").write_text(json.dumps({"posting_ids": [ids[k][0] for k in order]}))
    payload = call(live, "/api/waiting", bearer=live.token).json()
    assert (payload["available"], payload["run_id"]) == (True, 10)
    assert [row["posting_id"] for row in payload["rows"]] == [ids["first"][0], ids["second"][0]]
    assert payload["rows"][0] == {
        "posting_id": ids["first"][0], "title": "Software Engineer", "company": "Acme first",
        "location": "Boston, MA", "found_days": 45, "posted_days": 50,
        "apply_url": "https://boards.test/apply",
    }
