"""The loopback review server (design §7.2, §7.3). Standard library `http.server` only.

`api.py` decides what a field means; this module owns the socket, the token, the headers and the
status codes. Everything below is a security decision that an adversarial review of revision 2
asked for, and each one is annotated with what it defends against, because a header nobody can
explain is a header the next change deletes.

**Bind 127.0.0.1 or refuse.** Not "warn and continue": the whole threat model rests on the socket
being unreachable from the network, and a warning is a thing that scrolls past. `0.0.0.0` and a LAN
address both raise `NonLoopbackBindError` before any socket exists.

**The token is stable per install**, in `{config_dir}/web-token` at mode 0600. A per-launch token
cannot be bookmarked, and it buys nothing anyway: it is handed to the browser opener, so it lands
in that process's argv where any same-user process can read it. What a token genuinely defends
against is a malicious page in the browser reaching loopback by DNS rebinding or a cross-site
form post, and a stable secret sent in a header defeats that just as well. The URL becomes
pinnable, which is worth three fewer actions at the start of every session.

**The token is accepted from the `Authorization` header and from nowhere else.** Not a query
string, not a cookie. A query string reaches server logs, browser history, and the `Referer` of
anything the page links to; accepting it "as a convenience" would quietly undo the reason the
client puts it in the fragment and calls `history.replaceState`. The client sends it as a bearer
header, so there is nothing to be convenient about.

**The `Host` header is checked against the bound authority**, which is the other half of the
rebinding defence: a page on `evil.test` that resolves that name to 127.0.0.1 still sends
`Host: evil.test`, and that is the request this refuses. `Origin` is checked for the same reason
in the other direction, and a preflight — which only a cross-origin caller ever sends — is
refused rather than answered.

**The CSP is a response header and never a `<meta>` tag.** A document-level policy would also
govern the Vite dev server's inline react-refresh preamble and break `npm run dev`; a response
header lets the shipped bundle be locked down while the dev server stays usable. The built
`index.html` carries no inline script and no inline style, so nothing needs relaxing.

**Nothing on this path is logged.** `log_message` is silenced deliberately: the answers panel
serves an address, a phone number and a salary expectation, and even the default request-line log
would write a URL to stderr. If a token ever did arrive in a query string, a log line is exactly
how it would escape.

**Reads open a read-only engine per request; the only writers are the four mark functions.** A
read-only open of a WAL store still creates `-shm` and `-wal` files, so "read-only" here means
this process does not modify the database — it does not mean the data directory can be mounted
read-only, and nothing should advertise that it can.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import mimetypes
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any, TypeVar, cast
from urllib.parse import parse_qs, quote, urlsplit

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import OperationalError

from boardwatch.core.clock import utcnow
from boardwatch.delivery.answers import AnswersError
from boardwatch.delivery.api import (
    GAPS_MAX_DAYS,
    NOTE_MAX_CHARS,
    SETTABLE_STATUSES,
    ApiContext,
    PdfFile,
    PdfIssue,
    SentCopyFile,
    answers_payload,
    application_events_payload,
    applied_payload,
    build_economics_payload,
    detail_payload,
    form_questions_payload,
    funnel_payload,
    gaps_panel_payload,
    local_today,
    near_miss_payload,
    queue_and_limits,
    rejected_payload,
    resolve_pdf,
    reveal,
    run_trends_payload,
    runs_payload,
    sent_check_payload,
    sent_copy_file,
    sent_snapshot,
    waiting_payload,
)
from boardwatch.delivery.companions import read_companions
from boardwatch.delivery.queue import reconcile_queue, refresh_queue
from boardwatch.delivery.queue_memo import QueueAnswer, QueueMemo
from boardwatch.eligibility.catalog import CatalogError
from boardwatch.eligibility.facts import ProfileRowInvalid
from boardwatch.eligibility.preflight import current_identity
from boardwatch.pipeline.run_status import read_run_status
from boardwatch.reports.fast_rejections import fast_rejections_payload
from boardwatch.reports.outcomes import count_withdrawn, load_records, outcomes_report
from boardwatch.store.applications import (
    ApplicationStatus,
    MarkOutcome,
    MarkResult,
    StatusChangeError,
    add_application_note,
    get_application,
    get_applications,
    latest_event_at,
    mark_job_applied,
    mark_job_unapplied,
    set_application_status,
    status_change_fields,
)
from boardwatch.store.board_health_queries import load_board_health
from boardwatch.store.company_hiring_queries import company_hiring
from boardwatch.store.db import (
    DB_FILENAME,
    StoreNeedsMigrationError,
    WalUnsafeFilesystemError,
    get_engine,
    get_readonly_engine,
    require_current_schema,
    schema_chain,
    write_connection,
)
from boardwatch.store.delivery_queries import delivered_unapplied
from boardwatch.store.funnel_queries import job_id_for_posting
from boardwatch.store.jd_change_queries import jd_changes, version_diff
from boardwatch.store.judge_agreement_queries import judge_agreement
from boardwatch.store.lead_aging_queries import lead_aging, source_yield
from boardwatch.store.posting_lifetime_queries import posting_lifetime
from boardwatch.store.queue_state import (
    clear_job_followup,
    manual_job_ids,
    mark_job_disputed,
    mark_job_manual,
    mark_job_not_senior,
    mark_job_reported,
    mark_job_skipped,
    set_job_followup,
    skipped_job_ids,
    unmark_job_disputed,
    unmark_job_manual,
    unmark_job_not_senior,
    unmark_job_reported,
    unmark_job_skipped,
)
from boardwatch.store.store_hygiene_queries import store_hygiene
from boardwatch.store.withdrawal_queries import withdrawals

#: The one address this server may bind. A frozenset so the refusal reads as a closed catalog
#: rather than as a `!=` somebody can widen without noticing.
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1"})

#: Stable per install, beside the config. Not in the data directory: it is a credential, not data,
#: and the data directory is the thing a user might sync between machines.
TOKEN_FILENAME = "web-token"
TOKEN_MODE = 0o600
TOKEN_BYTES = 32

#: No inline script, no inline style, no remote origin, no framing, no form posts. `default-src
#: 'none'` makes every directive a deliberate addition rather than a leftover.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

JSON_TYPE = "application/json; charset=utf-8"

#: The SQLite result codes that mean contention, by number, from `sqlite3.Error.sqlite_errorcode`.
#: Read as a code and never by matching "database is locked" in a message: this repository
#: classifies at the raise site, and a driver is free to reword its prose.
SQLITE_BUSY = 5
SQLITE_LOCKED = 6
#: The EXTENDED code a DEFERRED read-then-write gets when an unrelated commit invalidates its
#: snapshot — which every route here is, since each reads before it writes. Its message is
#: `database is locked` too, so prose cannot tell it from `SQLITE_BUSY`, and it is NOT 5: an
#: obsolete WAL read snapshot cannot be upgraded in place, so SQLite refuses immediately instead
#: of consulting `busy_timeout`. Retrying the WHOLE transaction is the only fix, which is exactly
#: what `_write` does.
SQLITE_BUSY_SNAPSHOT = 517

#: A bounded retry, then 503. The point is the bound: `get_engine`'s 5000 ms default would make a
#: contended write look like a hung page, and a stall ending in a traceback is the worst of both.
WRITE_ATTEMPTS = 3
WRITE_BUSY_TIMEOUT_MS = 300
READ_BUSY_TIMEOUT_MS = 500

#: The two named refusals the follow-up route answers with, as constants because the client and
#: the tests both assert on the exact string and a reworded copy in either place is a silent pass.
FOLLOWUP_DATE_REASON = 'expected {"date": "YYYY-MM-DD"}'
#: A fat-finger guard, not a policy: the realistic slip is a mistyped YEAR, which parks a lead's
#: follow-up a decade away where nothing will ever surface it again. 366 rather than 365 so "this
#: time next year" across a leap year is still accepted.
#:
#: Bounded in BOTH directions, because the slip runs both ways and the past is the worse half: a
#: date input fills its segments left to right, so typing the year of `2026-09-20` walks through
#: `0002-09-20`, `0020-09-20` and `0202-09-20`, every one of them `<= today` and therefore due
#: forever. A recent past date is still accepted — overdue is a real state, and surfacing it is
#: what `follow_up_due` is for.
FOLLOWUP_MAX_DAYS = 366
FOLLOWUP_RANGE_REASON = f"a follow-up date must be within {FOLLOWUP_MAX_DAYS} days of today"

#: Cap on a request body, in bytes. Only the batch routes read one. 64 KiB carries roughly 7,000
#: ids against a queue measured at 392, and the point of the cap is that a claimed
#: `Content-Length` can never make this handler allocate what it says.
MAX_BODY_BYTES = 64 * 1024

#: What one unit of work handed to `_write` returns. The bounded-retry path is shared by the
#: per-item marks, which answer with a `MarkResult`, and by the batch routes, which answer with
#: two lists of ids; a generic keeps ONE write path rather than a second copy of the retry.
_T = TypeVar("_T")

_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_QUEUE = re.compile(r"^/api/queue$")
#: Every path id is capped at 18 digits, inside SQLite's signed 64-bit INTEGER, so a longer one is
#: not a route (a 404) instead of an `OverflowError` that drops the connection unanswered (T337).
_QUEUE_ITEM = re.compile(r"^/api/queue/(\d{1,18})$")
#: The BATCH skip and manual moves, and their undos. Disjoint from `_QUEUE_ACTION` by
#: construction: that one requires a posting id, so `skip` can never be read as one.
_QUEUE_BATCH = re.compile(r"^/api/queue/(skip|unskip|manual|unmanual)$")
#: Each batch verb's write, and the response key naming the ids it acted on. ONE key per
#: dimension for both directions, so an undo needs no second parser.
_BATCH_WRITES: dict[str, tuple[Callable[[Connection, int, datetime], None], str]] = {
    "skip": (lambda conn, job_id, at: mark_job_skipped(conn, job_id=job_id, at=at), "skipped"),
    "unskip": (lambda conn, job_id, _at: unmark_job_skipped(conn, job_id=job_id), "skipped"),
    "manual": (lambda conn, job_id, at: mark_job_manual(conn, job_id=job_id, at=at), "manual"),
    "unmanual": (lambda conn, job_id, _at: unmark_job_manual(conn, job_id=job_id), "manual"),
}
#: What each batch verb's state is now, and whether the verb sets it or clears it.
_BATCH_STATE: dict[str, tuple[Callable[[Connection], dict[int, str]], bool]] = {
    "skip": (skipped_job_ids, True),
    "unskip": (skipped_job_ids, False),
    "manual": (manual_job_ids, True),
    "unmanual": (manual_job_ids, False),
}
_QUEUE_ACTION = re.compile(
    r"^/api/queue/(\d{1,18})/"
    r"(applied|unapplied|reapplied|skipped|unskip|reported|unreport|disputed|undispute|followup|unfollowup"
    r"|manual|unmanual|not-senior|senior|reveal)$"
)
#: The applied history's follow-up write, keyed on a JOB rather than a posting. Disjoint from
#: every `_QUEUE*` route above by prefix: an imported application has no posting the queue
#: delivered, so `_QUEUE_ACTION` can never reach it, while the stored key was job-keyed from the
#: start (`queue.followup.<job_id>`). Only these two actions are mounted here — a page that is
#: otherwise read-only gains no lane, verdict or applied-state write.
_APPLIED_ACTION = re.compile(r"^/api/applied/(\d{1,18})/(followup|unfollowup)$")
#: One APPLICATION, keyed on `applications.id` — a different id space from both the posting ids of
#: `_QUEUE_ACTION` and the job ids of `_APPLIED_ACTION`, which is why it has its own prefix: an id
#: read in the wrong space would write to somebody else's application.
#: `_note_field`'s "already answered with a 400", distinct from None, which means "no note".
_INVALID = object()

_APPLICATION = re.compile(r"^/api/applications/(\d{1,18})/(events|status|note)$")
#: T386. GET only, and its own pattern rather than a fourth `_APPLICATION` verb: that pattern's POST
#: branch sends every verb but `status` to the note writer.
_APPLICATION_SENT = re.compile(r"^/api/applications/(\d{1,18})/sent(/pdf)?$")
_PDF = re.compile(r"^/api/pdf/(\d{1,18})$")
_POSTING_DIFF = re.compile(r"^/api/postings/(\d{1,18})/diff$")
_RUN = re.compile(r"^/api/runs/(\d{1,18})$")
_ASSET = re.compile(r"^/assets/(.+)$")
#: A probe's challenge: 16 random bytes as hex, and nothing else.
_NONCE = re.compile(r"[0-9a-f]{32}")
#: A probe's expected answer: a SHA-256 HMAC as lowercase hex, and nothing else.
_PROOF = re.compile(r"[0-9a-f]{64}")
#: Cap on the probe's reply, in bytes. The real one is ~80; a listener that is not a viewer gets
#: this much read and no more.
_HELLO_MAX_BYTES = 4096
#: The bundle's entry script as the index document on disk names it — Vite's content-hashed name,
#: so it changes exactly when the built page does.
_ENTRY_SCRIPT = re.compile(r'<script[^>]*\bsrc="/assets/([A-Za-z0-9._-]+\.js)"')


class NonLoopbackBindError(RuntimeError):
    """The requested bind address is not loopback. Typed, and raised before any socket exists."""

    def __init__(self, host: str) -> None:
        self.host = host
        super().__init__(
            f"refusing to bind {host!r}: the review server serves the owner's answers, résumé "
            f"and third-party job text, and is only ever reachable from this machine. "
            f"Permitted: {', '.join(sorted(LOOPBACK_ADDRESSES))}"
        )


class BundleMissingError(RuntimeError):
    """The built web bundle is absent from the installed package."""


def load_or_create_token(config_dir: Path) -> str:
    """The install's bearer token, created on first use at mode 0600.

    `os.open` with `O_CREAT | O_EXCL` and an explicit mode, rather than `write_text` followed by
    `chmod`: the two-step version leaves the secret world-readable for the window between them,
    and the exclusive create is also what makes two simultaneous first launches produce one token
    instead of racing each other to overwrite it.

    An existing file's token is reused and never rewritten, but its mode is reset to 0600: a
    restored or copied file can arrive with broader permissions. A file already at 0600 is left
    untouched, so a read-only mount of a correct token still works. An empty or whitespace-only one
    is treated as absent, because a zero-byte token would authenticate every request that sent
    nothing.
    """
    path = config_dir / TOKEN_FILENAME
    existing = _read_token(path)
    if existing is not None:
        if path.stat().st_mode & 0o777 != TOKEN_MODE:
            os.chmod(path, TOKEN_MODE)
        return existing
    config_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, TOKEN_MODE)
    except FileExistsError:
        raced = _read_token(path)
        if raced is not None:
            # Another launch won the race; its token is as good as this one would have been.
            return raced
        # The file exists and holds no usable token, so it is corrupt rather than contended —
        # and re-raising here would brick the command permanently on a single truncated write.
        return _replace_token(path, token)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(token)
    # Windows ignores the `os.open` mode bits, so the mode is asserted rather than assumed.
    os.chmod(path, TOKEN_MODE)
    return token


def _replace_token(path: Path, token: str) -> str:
    """Replace an unusable token file atomically, through a sibling temp file.

    Not a truncate-in-place: that leaves a zero-byte token on disk for the width of the write,
    and a zero-byte token is one `_read_token` reports as absent while a concurrent reader could
    have loaded it. `os.replace` makes the file go from the old content to the new one with no
    observable state in between, and the temp file carries the restrictive mode from creation.
    """
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, TOKEN_MODE)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(token)
    os.chmod(temp, TOKEN_MODE)
    os.replace(temp, path)
    return token


def _read_token(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value or None


def static_root() -> Path:
    """The built bundle's directory inside the installed package.

    Resolved through `importlib.resources.files` on the `boardwatch` package rather than from
    `__file__`, because a `__file__`-relative path is not reachable in every installed layout —
    the same route `eligibility/catalog.py` and `delivery/answers.py` use for their shipped data.
    `boardwatch/web/` carries no `__init__.py` on purpose (it holds no Python), so the traversal
    starts at the package that does.
    """
    return Path(str(files("boardwatch") / "web" / "static"))


@dataclass(frozen=True)
class ServerDeps:
    """Everything a request needs. Frozen: nothing a request does may change what the next
    request is authorised against."""

    ctx: ApiContext
    token: str
    authority: str
    #: `code_fingerprint()` when this process started: the Python it imported then is the Python
    #: it serves until it exits, whatever the checkout on disk has since become (D-360).
    code_fingerprint: str
    #: `schema_chain()` when this process started: the revisions the code it imported then knows. A
    #: pull since can put newer migrations on disk, but this process does not run them, and it
    #: reads an unmigrated store fine until it is restarted.
    schema_chain: tuple[str, ...]


class ReviewServer(ThreadingHTTPServer):
    """Threaded so a slow PDF read cannot block the page that asked for it.

    `daemon_threads` because a browser holding a keep-alive connection open must not keep the
    process alive after Ctrl-C.

    `request_queue_size` because a browser opens up to six connections at once, and the standard
    library's 5 let macOS reset one: the page then said its list could not be loaded.
    """

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address: tuple[str, int], *, ctx: ApiContext, token: str) -> None:
        host = address[0]
        if host not in LOOPBACK_ADDRESSES:
            raise NonLoopbackBindError(host)
        super().__init__(address, ReviewHandler)
        # AFTER binding, because port 0 means "any free port" and the Host check has to compare
        # against the port that was actually chosen.
        self.deps = ServerDeps(
            ctx=ctx,
            token=token,
            authority=f"{host}:{self.server_address[1]}",
            code_fingerprint=code_fingerprint(),
            schema_chain=schema_chain(),
        )
        self.queue_memo = QueueMemo(ctx, lambda: _queue_answer(self.deps))

    @property
    def url(self) -> str:
        """The pinnable session URL, token in the FRAGMENT so it never reaches a server log, the
        browser's history, or a `Referer`."""
        return f"http://{self.deps.authority}/#{self.deps.token}"


class ReviewHandler(BaseHTTPRequestHandler):
    """One request. Every path through here ends in exactly one `_send`."""

    protocol_version = "HTTP/1.1"
    server_version = "boardwatch"
    # Suppresses the Python version from every response's `Server` header. Not defence in depth so
    # much as not volunteering the interpreter build to whatever reached this socket.
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        """Silence. See the module docstring: the answers panel is on this path.

        `format` shadows a builtin because the base class named it that; overriding with a
        different name would not override anything.
        """

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:
        """A preflight is only ever sent by a cross-origin request, and there is no legitimate
        cross-origin caller. Refused without a single `Access-Control-*` header, because answering
        one is what would make the cross-origin request possible."""
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "cross-origin preflight is not served")

    # ------------------------------------------------------------------------------- dispatch

    @property
    def _deps(self) -> ServerDeps:
        return cast(ReviewServer, self.server).deps

    def _dispatch(self, method: str) -> None:
        deps = self._deps
        # Host first: a rebinding attempt should not reach routing, let alone the database.
        if self.headers.get("Host") != deps.authority:
            self._error(HTTPStatus.FORBIDDEN, "unexpected Host")
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{deps.authority}":
            self._error(HTTPStatus.FORBIDDEN, "cross-origin request refused")
            return
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            self._static(method, path)
            return
        if method == "GET" and path == "/api/hello":
            # The one unauthenticated API route, and it carries no data: it proves to a CLI that
            # this listener holds the owner's token and serves the store it asked for, without the
            # CLI ever sending the token (see `viewer_answers`).
            self._hello()
            return
        if not self._authorised(deps.token):
            self._error(HTTPStatus.UNAUTHORIZED, "a bearer token is required")
            return
        try:
            self._api(method, path)
        except OperationalError as exc:
            if not _is_locked(exc):
                raise
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "the store is busy; try again")
        except FileNotFoundError:
            # `get_readonly_engine` refuses to invent a store it was asked only to read.
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "no store yet; run boardwatch first")
        except ProfileRowInvalid as exc:
            # T7 made the profile parsers RAISE rather than fail closed to an empty model, and
            # `answers.py` reads them for the work-authorisation prefill. Answered here for the
            # same reason the WAL check below is: an escaping exception resets the connection and
            # the browser shows a bare network error, where this condition has a precise
            # explanation the owner needs — WHICH column of their profile row is unreadable.
            # Deliberately not degraded to an empty prefill: that would hide a corrupt row behind
            # a blank form field.
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE, f"profile row unusable — {exc.column}: {exc.reason}"
            )
        except WalUnsafeFilesystemError as exc:
            # The read-only opener KEEPS this check, so it fires per request rather than at
            # start-up. Answered rather than allowed to escape: an escaping exception resets the
            # connection, and the browser then shows a network error for a condition that has a
            # precise explanation the owner needs to read.
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        except StoreNeedsMigrationError as exc:
            # The viewer never migrates (D-279), so a pull that carried a migration leaves it
            # reading a store the next run has not upgraded: `no such column`, a reset connection.
            # Answered by name instead, and `/api/version` carries the same fact for the banner.
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": str(exc),
                    "store_needs_migration": True,
                    "db_revision": exc.db_revision,
                    "code_revision": exc.code_revision,
                },
            )
        except CatalogError as exc:
            # A malformed local `rules.yaml` override: every route that resolves the current
            # identity loads it. Answered for the same reason as the two above — the owner needs
            # the parser's message, not a reset connection.
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"rules.yaml unusable — {exc}")

    def _hello(self) -> None:
        nonces = parse_qs(urlsplit(self.path).query).get("nonce", [])
        nonce = nonces[0] if len(nonces) == 1 else ""
        if not _NONCE.fullmatch(nonce):
            self._error(HTTPStatus.BAD_REQUEST, "expected ?nonce=<32 hex>")
            return
        deps = self._deps
        self._json(
            HTTPStatus.OK,
            {"proof": viewer_proof(deps.token, nonce, deps.authority, deps.ctx)},
        )

    def _authorised(self, token: str) -> bool:
        """`Authorization: Bearer <token>`, and nothing else. A token in the query string is not
        looked for and therefore cannot be accepted.

        `compare_digest` so the comparison does not leak the matching prefix length.
        """
        header = self.headers.get("Authorization", "")
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer" or not presented:
            return False
        return secrets.compare_digest(presented, token)

    def _api(self, method: str, path: str) -> None:
        deps = self._deps
        if method == "GET":
            if _QUEUE.match(path):
                self._send(
                    HTTPStatus.OK, cast(ReviewServer, self.server).queue_memo.body(), JSON_TYPE
                )
                return
            if (item := _QUEUE_ITEM.match(path)) is not None:
                self._detail(int(item.group(1)))
                return
            if (pdf := _PDF.match(path)) is not None:
                self._pdf(int(pdf.group(1)))
                return
            if path == "/api/applied":
                # Read-only through `_read`, exactly like `/api/queue`: a per-request read-only
                # connection, 503 on a busy store, and no write path on this route at all.
                self._json(HTTPStatus.OK, self._read(applied_payload))
                return
            if path == "/api/outcomes":
                # T398: the same report as `stats outcomes`, read-only like `/api/applied`.
                self._json(HTTPStatus.OK, self._read(
                    lambda conn, _ctx: outcomes_report(
                        load_records(conn), utcnow(), withdrawn=count_withdrawn(conn)
                    )
                ))
                return
            if path == "/api/fast-rejections":
                # T400: the same list as `stats outcomes --fast-rejections`, read-only.
                self._json(HTTPStatus.OK, self._read(
                    lambda conn, ctx: fast_rejections_payload(conn, ctx.settings)
                ))
                return
            if path == "/api/version":
                # What the page needs to tell its reader the viewer is stale: the bundle on disk
                # (the page compares it with the one it loaded), whether the package's Python
                # has changed under this process since it started, and whether the store is
                # behind that Python. The last is advice like the others: a store that cannot be
                # read says nothing here, and the routes that read it say why.
                try:
                    self._require_current_store()
                    store_needs_migration = False
                except StoreNeedsMigrationError:
                    store_needs_migration = True
                except (OperationalError, OSError, WalUnsafeFilesystemError):
                    store_needs_migration = False
                self._json(
                    HTTPStatus.OK,
                    {
                        "bundle": bundle_entry(),
                        "code_changed": code_fingerprint() != deps.code_fingerprint,
                        "store_needs_migration": store_needs_migration,
                    },
                )
                return
            if path == "/api/rejected":
                # A read through `_read`, like the queue it is the other half of.
                self._json(HTTPStatus.OK, self._read(rejected_payload))
                return
            if path == "/api/waiting":
                self._json(HTTPStatus.OK, self._read(waiting_payload))
                return
            if path == "/api/answers":
                self._answers()
                return
            if path == "/api/form-questions":
                self._json(HTTPStatus.OK, self._read(form_questions_payload))
                return
            if path == "/api/judge-agreement":
                agreement = self._read(lambda conn, _ctx: judge_agreement(conn))
                self._json(HTTPStatus.OK, agreement)
                return
            if path == "/api/withdrawals":
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: withdrawals(conn)))
                return
            if path == "/api/lead-aging":
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: lead_aging(conn)))
                return
            if path == "/api/source-yield":
                by_source = self._read(lambda conn, _ctx: {"sources": source_yield(conn)})
                self._json(HTTPStatus.OK, by_source)
                return
            if path == "/api/posting-lifetime":
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: posting_lifetime(conn)))
                return
            if path == "/api/store-hygiene":
                db_path = (deps.ctx.settings.data_dir / DB_FILENAME).resolve()
                self._json(
                    HTTPStatus.OK,
                    self._read(
                        lambda conn, ctx: store_hygiene(
                            conn, db_path, recorded=run_trends_payload(conn, ctx)["runs"]
                        )
                    ),
                )
                return
            if path == "/api/jd-changes":
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: jd_changes(conn)))
                return
            if (diff := _POSTING_DIFF.match(path)) is not None:
                self._posting_diff(int(diff.group(1)))
                return
            if path == "/api/company-hiring":
                hiring = self._read(
                    lambda conn, ctx: company_hiring(conn, current_identity(conn, ctx.settings))
                )
                self._json(HTTPStatus.OK, hiring)
                return
            if path == "/api/gaps":
                self._gaps()
                return
            if path == "/api/near-misses":
                # A file read: the report is stored by the nightly run, never computed here.
                self._json(HTTPStatus.OK, near_miss_payload(deps.ctx))
                return
            if path == "/api/companions":
                # Files only, no store connection: a held scan lock cannot hide a companion's
                # report of the very failure it caused (T294).
                companions = read_companions(deps.ctx.settings.data_dir)
                self._json(HTTPStatus.OK, {"companions": companions})
                return
            if path == "/api/run-status":
                # A file read, no store connection, like `/api/companions`: the run holds the
                # store's writer while it goes, and this is how far along it is (T287).
                status = read_run_status(deps.ctx.settings.data_dir)
                self._json(HTTPStatus.OK, {"run_status": status})
                return
            if path == "/api/runs":
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: runs_payload(conn)))
                return
            if path == "/api/runs/trends":
                self._json(HTTPStatus.OK, self._read(run_trends_payload))
                return
            if path == "/api/build-economics":
                self._json(HTTPStatus.OK, self._read(build_economics_payload))
                return
            if path == "/api/board-health":
                # Latest scan per board only (T305): one grouped pass, never the scan history.
                self._json(HTTPStatus.OK, self._read(lambda conn, _ctx: load_board_health(conn)))
                return
            if (app := _APPLICATION.match(path)) is not None and app.group(2) == "events":
                self._application_events(int(app.group(1)))
                return
            if (sent := _APPLICATION_SENT.match(path)) is not None:
                if sent.group(2) is None:
                    self._application_sent(int(sent.group(1)))
                else:
                    self._application_sent_pdf(int(sent.group(1)))
                return
            if (run := _RUN.match(path)) is not None:
                payload = funnel_payload(deps.ctx, int(run.group(1)))
                if payload is None:
                    self._error(HTTPStatus.NOT_FOUND, "no funnel artifact for that run")
                    return
                self._json(HTTPStatus.OK, payload)
                return
        if method == "POST" and (batch := _QUEUE_BATCH.match(path)) is not None:
            self._queue_batch(batch.group(1))
            return
        if method == "POST" and (action := _QUEUE_ACTION.match(path)) is not None:
            self._action(int(action.group(1)), action.group(2))
            return
        if (
            method == "POST"
            and (app := _APPLICATION.match(path)) is not None
            and app.group(2) != "events"
        ):
            if app.group(2) == "status":
                self._application_status(int(app.group(1)))
            else:
                self._application_note(int(app.group(1)))
            return
        if method == "POST" and (applied := _APPLIED_ACTION.match(path)) is not None:
            self._applied_followup(
                int(applied.group(1)), clearing=applied.group(2) == "unfollowup"
            )
            return
        self._error(HTTPStatus.NOT_FOUND, f"{method} {path} is not a route")

    # -------------------------------------------------------------------------------- reading

    def _require_current_store(self) -> None:
        _require_current_store(self._deps)

    def _read(self, work: Any) -> dict[str, Any]:
        return _read_store(self._deps, work)

    def _detail(self, posting_id: int) -> None:
        payload = self._read(
            lambda conn, ctx: {
                "detail": detail_payload(
                    conn, ctx, posting_id,
                    past_limit=cast(ReviewServer, self.server).queue_memo.past_limit,
                )
            }
        )["detail"]
        if payload is None:
            self._error(HTTPStatus.NOT_FOUND, "no delivered lead for that posting")
            return
        self._json(HTTPStatus.OK, payload)

    def _posting_diff(self, posting_id: int) -> None:
        query = parse_qs(urlsplit(self.path).query)
        ids = []
        for key in ("from", "to"):
            given = query.get(key, [])
            # ASCII digits only: `str.isdigit` also accepts superscripts that `int` rejects.
            if len(given) != 1 or not re.fullmatch(r"[0-9]{1,18}", given[0]):
                self._error(HTTPStatus.BAD_REQUEST, "expected ?from=<version id>&to=<version id>")
                return
            ids.append(int(given[0]))
        diff = self._read(
            lambda conn, _ctx: {"diff": version_diff(conn, posting_id, ids[0], ids[1])}
        )["diff"]
        if diff is None:
            self._error(HTTPStatus.NOT_FOUND, "those versions are not both of that posting")
            return
        self._json(HTTPStatus.OK, diff)

    def _gaps(self) -> None:
        """`GET /api/gaps?days=N` (T384): N a whole number of days, 1 to `GAPS_MAX_DAYS`."""
        given = parse_qs(urlsplit(self.path).query).get("days", [])
        # ASCII digits only, as `_posting_diff` reads its ids: `str.isdigit` takes superscripts.
        days = int(given[0]) if len(given) == 1 and re.fullmatch(r"[0-9]{1,3}", given[0]) else 0
        if not 1 <= days <= GAPS_MAX_DAYS:
            self._error(HTTPStatus.BAD_REQUEST, f"expected ?days=<1 to {GAPS_MAX_DAYS}>")
            return
        self._json(
            HTTPStatus.OK, self._read(lambda conn, ctx: gaps_panel_payload(conn, ctx, days=days))
        )

    def _answers(self) -> None:
        try:
            self._json(HTTPStatus.OK, self._read(answers_payload))
        except AnswersError as exc:
            # The typed refusal, named. `AnswersViolation` carries no VALUE by construction, so
            # this says which field is wrong without putting its content on the wire.
            self._json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "issue": str(exc.violation.issue),
                    "message": exc.violation.message,
                    "where": exc.violation.where,
                },
            )

    def _pdf(self, posting_id: int) -> None:
        resolved = self._resolve_pdf(posting_id)
        if isinstance(resolved, PdfIssue):
            status = (
                HTTPStatus.FORBIDDEN
                if resolved is PdfIssue.OUTSIDE_ROOT
                else HTTPStatus.NOT_FOUND
            )
            self._error(status, str(resolved))
            return
        try:
            body = resolved.path.read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, str(PdfIssue.MISSING_FILE))
            return
        self._send(
            HTTPStatus.OK,
            body,
            "application/pdf",
            extra={"Content-Disposition": _disposition(resolved.filename)},
        )

    def _resolve_pdf(self, posting_id: int) -> PdfFile | PdfIssue:
        deps = self._deps
        self._require_current_store()
        engine = get_readonly_engine(
            deps.ctx.settings.data_dir, busy_timeout_ms=READ_BUSY_TIMEOUT_MS
        )
        try:
            with engine.connect() as conn:
                return resolve_pdf(conn, deps.ctx, posting_id)
        finally:
            engine.dispose()

    # -------------------------------------------------------------------------------- writing

    def _action(self, posting_id: int, action: str) -> None:
        deps = self._deps
        if action == "reveal":
            self._json(HTTPStatus.OK, reveal(deps.ctx, posting_id))
            return
        if action in ("skipped", "unskip"):
            self._skip(posting_id, skip=action == "skipped")
            return
        if action in ("reported", "unreport"):
            self._report(posting_id, report=action == "reported")
            return
        if action in ("manual", "unmanual"):
            self._manual(posting_id, manual=action == "manual")
            return
        if action in ("not-senior", "senior"):
            self._not_senior(posting_id, marked=action == "not-senior")
            return
        if action in ("followup", "unfollowup"):
            self._followup(posting_id, clearing=action == "unfollowup")
            return
        if action in ("disputed", "undispute"):
            self._dispute(posting_id, dispute=action == "disputed")
            return
        # T385. What is being sent, read BEFORE the write transaction on a read connection: a
        # detail read and a PDF hash must not hold the write lock. `mark_job_applied` writes it
        # only when the mark records a move into applied, never on an `unchanged` re-POST.
        sent = (
            self._read(lambda conn, ctx: {"sent": sent_snapshot(conn, ctx, posting_id)})["sent"]
            if action == "applied"
            else None
        )
        # `reapplied` is the Undo of `unapplied` (group D follow-up 12): the same submission put
        # back, with no new `sent` and its `submitted_at` kept.
        result = self._write(
            lambda conn: (
                mark_job_applied(conn, posting_id=posting_id, source="web", sent=sent)
                if action == "applied"
                else mark_job_applied(conn, posting_id=posting_id, source="web", revert=True)
                if action == "reapplied"
                else mark_job_unapplied(conn, posting_id=posting_id, source="web")
            )
        )
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        if result.outcome is MarkOutcome.NO_JOB:
            self._error(HTTPStatus.CONFLICT, "that posting is not anchored to a job")
            return
        self._reconcile()
        self._json(HTTPStatus.OK, {"outcome": str(result.outcome), "job_id": result.job_id})

    def _skip(self, posting_id: int, *, skip: bool) -> None:
        """Skip state keys on the canonical `job_id`, matching `applications`, so a skip survives
        its posting being revised, closed or regrouped."""

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if skip:
                mark_job_skipped(conn, job_id=job_id, at=utcnow())
            else:
                unmark_job_skipped(conn, job_id=job_id)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._reconcile()
        self._json(HTTPStatus.OK, {"outcome": "skipped" if skip else "unskipped"})

    def _queue_batch(self, verb: str) -> None:
        """Skip — or un-skip, or move to / back from the manual list — a whole selection in ONE
        transaction. Skip is the case described below; manual is the same shape on its own key.

        Nothing here is a second skip implementation. It is the per-item route's own work, called
        per id: `mark_job_skipped` / `unmark_job_skipped` keyed on the canonical `job_id`, inside
        the same `_write` bounded retry, followed by the same `_reconcile` folder move. So a batch
        and a single row cannot mean different things, and the undo is one write rather than N.

        An id that names no standing lead is REPORTED in `failed` rather than refused. A 404 for
        the whole batch would throw away the decision the owner made about every other id in it,
        and the owner's selection is the expensive part. The standing set is `delivered_unapplied`
        — the queue page's own definition of a lead still in front of the owner — so this mints no
        second opinion about which leads exist, and no `queue.skipped.<id>` key is ever written
        for an id that is not one. It is read ONCE per batch, not once per id — and on its own
        read-only connection BEFORE the write transaction (F6): it takes seconds on a real store,
        and inside the write lock it would lock a committing run out for all of them. It is a
        filter, not an invariant, so a lead that leaves the standing set in between is at worst
        skipped, which `reconcile_queue`'s precedence already ranks below applied.
        """
        job_ids = self._batch_ids()
        if job_ids is None:
            return
        standing: set[int] = self._read(
            lambda conn, _ctx: {
                "standing": {row.job_id for row in delivered_unapplied(conn, skipped=set())}
            }
        )["standing"]

        write, key = _BATCH_WRITES[verb]
        held, setting = _BATCH_STATE[verb]

        def work(conn: Connection) -> tuple[list[int], list[int], list[int]]:
            done: list[int] = []
            unknown: list[int] = []
            already: list[int] = []
            at = utcnow()
            before = held(conn)
            for job_id in job_ids:
                if job_id not in standing:
                    unknown.append(job_id)
                    continue
                if (job_id in before) is setting:
                    already.append(job_id)
                    continue
                write(conn, job_id, at)
                done.append(job_id)
            return done, unknown, already

        result = self._write(work)
        if result is None:
            return
        self._reconcile()
        # `skipped` (or `manual`) for both directions, exactly as the request path names both `skip`
        # and `unskip`: the key means "the ids this call CHANGED", so one client shape covers both
        # and the undo needs no second parser. An id that was already so is named apart: an undo
        # that took it back would reverse a decision made earlier, perhaps in another window.
        self._json(
            HTTPStatus.OK, {key: result[0], "failed": result[1], "already": result[2]}
        )

    def _batch_ids(self) -> list[int] | None:
        """`{"job_ids": [...]}` as a de-duplicated list of ints in request order, or None once
        this has already answered with a 4xx.

        A bool is rejected explicitly. `isinstance(True, int)` is True in Python, so the plain
        type check alone would read `true` as job 1 and skip whichever lead holds that id — a
        malformed body writing to the store is the one outcome a parser must not have.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Content-Length is not a number")
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            # Deliberately NOT drained. `protocol_version` is HTTP/1.1, so a body left unread
            # would be parsed as the next request line on a kept-alive connection.
            self.close_connection = True
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the batch is too large")
            return None
        try:
            parsed = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "the body is not JSON")
            return None
        ids = parsed.get("job_ids") if isinstance(parsed, dict) else None
        if not isinstance(ids, list) or any(
            not isinstance(entry, int) or isinstance(entry, bool) for entry in ids
        ):
            self._error(HTTPStatus.BAD_REQUEST, 'expected {"job_ids": [<integer>, ...]}')
            return None
        # De-duplicated because the response pairs an id with an outcome, and an id listed twice
        # would be reported twice for one decision.
        return list(dict.fromkeys(cast("list[int]", ids)))

    def _report(self, posting_id: int, *, report: bool) -> None:
        """Flag a lead as wrongly-called-eligible (or clear that flag). Keys on the canonical
        `job_id`, exactly like skip, so the flag survives its posting being revised or regrouped.

        A report is deliberately its own dimension, not a skip: it says "hold this for
        investigation", so an investigator can find every reported lead by its `queue.reported.*`
        key and read back the frozen evidence chain that cleared it."""

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if report:
                mark_job_reported(conn, job_id=job_id, at=utcnow())
            else:
                unmark_job_reported(conn, job_id=job_id)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._reconcile()
        self._json(HTTPStatus.OK, {"outcome": "reported" if report else "unreported"})

    def _manual(self, posting_id: int, *, manual: bool) -> None:
        """Move a lead to the owner's apply-by-hand list, or back. Keyed on the canonical `job_id`
        like skip and report, and reconciled like them: the folder moves to or from `_manual`."""

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if manual:
                mark_job_manual(conn, job_id=job_id, at=utcnow())
            else:
                unmark_job_manual(conn, job_id=job_id)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._reconcile()
        self._json(HTTPStatus.OK, {"outcome": "manual" if manual else "unmanual"})

    def _not_senior(self, posting_id: int, *, marked: bool) -> None:
        """Record — or withdraw — the owner's "this is not above my level" (T430). The lead leaves
        the two seniority holds and lands wherever the rest of the gate puts it."""

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if marked:
                mark_job_not_senior(conn, job_id=job_id, at=utcnow())
            else:
                unmark_job_not_senior(conn, job_id=job_id)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._reconcile()
        self._json(HTTPStatus.OK, {"outcome": "not_senior" if marked else "senior"})

    def _dispute(self, posting_id: int, *, dispute: bool) -> None:
        """Record — or withdraw — the owner's disagreement with a lead's rejection.

        Keyed on the canonical `job_id`, like report. No `_reconcile`, like follow-up: a dispute
        changes no verdict and no lane, so the lead's folder stays in `_ineligible`. It is a record
        for the next precision audit, not a release.
        """

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if dispute:
                mark_job_disputed(conn, job_id=job_id, at=utcnow())
            else:
                unmark_job_disputed(conn, job_id=job_id)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._json(HTTPStatus.OK, {"outcome": "disputed" if dispute else "undisputed"})

    def _followup(self, posting_id: int, *, clearing: bool) -> None:
        """Pin a follow-up date to a lead, or drop the one it has.

        The same `job_id` keying and the same bounded retry as skip and report, and deliberately
        NOT the same aftermath: there is no `_reconcile` call below, because a follow-up moves no
        folder. It is a note ON a lead — it changes no lane, no verdict and no
        applied/skipped/reported state, so a lead that is marked applied keeps it, which is the
        case the feature exists for.
        """
        on = None if clearing else self._followup_date()
        if not clearing and on is None:
            return

        def work(conn: Connection) -> MarkResult:
            job_id = job_id_for_posting(conn, posting_id)
            if job_id is None:
                return MarkResult(MarkOutcome.NO_POSTING)
            if on is None:
                clear_job_followup(conn, job_id=job_id)
            else:
                set_job_followup(conn, job_id=job_id, on=on)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no such posting")
            return
        self._followup_json(on)

    def _applied_followup(self, job_id: int, *, clearing: bool) -> None:
        """The same note, written from the applied history, where the id is a JOB.

        D-517 measured the gap this closes: 58 of 61 applications were IMPORTED, so they carry no
        posting the queue ever delivered, and every follow-up route keyed on one — the date input
        existed on 3 rows out of 61. Nothing about the STORED state changes: the key was
        `queue.followup.<job_id>` from the start, and `followup_job_dates` already resolved it for
        this page's reads. Only the write had no door.

        Guarded on the job holding an application, through the reader `track` already uses. The id
        arrives off the wire, so without that check this would write state for any integer — and
        for a job with no application the page it serves would not show the row it had written.

        No `_reconcile`, for `_followup`'s reason: a follow-up moves no folder. And no new
        `applications` write of any kind, which is what keeps one writer per intent on that table.
        """
        on = None if clearing else self._followup_date()
        if not clearing and on is None:
            return

        def work(conn: Connection) -> MarkResult:
            if not get_applications(conn, job_id):
                return MarkResult(MarkOutcome.NO_POSTING)
            if on is None:
                clear_job_followup(conn, job_id=job_id)
            else:
                set_job_followup(conn, job_id=job_id, on=on)
            return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id)

        result = self._write(work)
        if result is None:
            return
        if result.outcome is MarkOutcome.NO_POSTING:
            self._error(HTTPStatus.NOT_FOUND, "no application on that job")
            return
        self._followup_json(on)

    def _application_events(self, application_id: int) -> None:
        payload = self._read(
            lambda conn, _ctx: {"events": application_events_payload(conn, application_id)}
        )["events"]
        if payload is None:
            self._error(HTTPStatus.NOT_FOUND, "no such application")
            return
        self._json(HTTPStatus.OK, payload)

    def _application_sent(self, application_id: int) -> None:
        payload = self._read(
            lambda conn, ctx: {"sent": sent_check_payload(conn, ctx, application_id)}
        )["sent"]
        if payload is None:
            self._error(HTTPStatus.NOT_FOUND, "no such application")
            return
        self._json(HTTPStatus.OK, payload)

    def _application_sent_pdf(self, application_id: int) -> None:
        """The `_applied/` copy, only when it hashes equal to the record (T386). Every other case
        is a 404 naming why, and never the canonical file in its place."""
        resolved = self._read(
            lambda conn, ctx: {"file": sent_copy_file(conn, ctx, application_id)}
        )["file"]
        if not isinstance(resolved, SentCopyFile):
            self._error(
                HTTPStatus.NOT_FOUND,
                "no record of what was sent" if resolved is None else f"sent copy {resolved}",
            )
            return
        self._send(
            HTTPStatus.OK,
            resolved.data,
            "application/pdf",
            extra={"Content-Disposition": _disposition(resolved.filename)},
        )

    def _application_status(self, application_id: int) -> None:
        """Move one application through its lifecycle: `{"status": ..., "note": ...}`, and
        optionally `"occurred_at"` (an ISO date, default today) and, for a move to
        `interviewing`, a `"stage"` (T397). A date in the future or before the application was
        submitted, or a stage outside the catalog or on another move, is refused (400).

        The writer is `set_application_status`, the one `track status` uses, so the web and the
        CLI append the same `status_change` event. A move to the status the application already
        holds writes NOTHING and answers `unchanged`: a re-POST is not an event. A note sent with
        such a move is refused (409) rather than dropped, because the page would otherwise report
        a note as saved that never was — notes on their own go to `/note`. Both are decided inside
        the one write transaction, so a move that races this one cannot slip between the check and
        the write.

        `_reconcile` follows a real move, because the queue folder follows the status: a latest
        attempt moved to `withdrawn` puts its lead back in the queue, and one moved back out of it
        takes the lead away again.
        """
        body = self._json_object()
        if body is None:
            return
        status = body.get("status")
        if not isinstance(status, str) or status not in SETTABLE_STATUSES:
            self._error(
                HTTPStatus.BAD_REQUEST,
                f"expected a status, one of: {', '.join(SETTABLE_STATUSES)}",
            )
            return
        note = self._note_field(body, required=False)
        if note is _INVALID:
            return
        to_status = cast("ApplicationStatus", status)
        text_note = cast("str | None", note)
        day, stage = body.get("occurred_at"), body.get("stage")
        if not isinstance(day, str | None) or not isinstance(stage, str | None):
            self._error(HTTPStatus.BAD_REQUEST, "occurred_at and stage must be strings")
            return
        # The toast's Undo of the change before this one (group D follow-up 12).
        revert = body.get("revert", False)
        if not isinstance(revert, bool):
            self._error(HTTPStatus.BAD_REQUEST, "revert must be true or false")
            return

        def work(conn: Connection) -> tuple[str, str | None]:
            current = get_application(conn, application_id)
            if current is None:
                return "missing", None
            try:
                occurred_at, detail = status_change_fields(
                    to_status=to_status, day=day, stage=stage,
                    not_before=latest_event_at(conn, application_id),
                )
            except StatusChangeError as exc:
                return "invalid", str(exc)
            if current.status == to_status:
                return ("conflict" if text_note is not None else "unchanged"), str(current.status)
            set_application_status(
                conn,
                application_id=application_id,
                to_status=to_status,
                source="web",
                note=text_note,
                occurred_at=occurred_at,
                detail=detail,
                revert=revert,
            )
            return "transitioned", str(current.status)

        result = self._write(work)
        if result is None:
            return
        outcome, from_status = result
        if outcome == "missing":
            self._error(HTTPStatus.NOT_FOUND, "no such application")
            return
        if outcome == "invalid":
            self._error(HTTPStatus.BAD_REQUEST, from_status or "invalid status change")
            return
        if outcome == "conflict":
            self._error(
                HTTPStatus.CONFLICT, f"the application is already {status}; add the note on its own"
            )
            return
        if outcome == "transitioned":
            self._reconcile()
        self._json(
            HTTPStatus.OK,
            {"outcome": outcome, "status": status, "from_status": from_status},
        )

    def _application_note(self, application_id: int) -> None:
        """Append `{"note": ...}` to one application's ledger. The status is not touched."""
        body = self._json_object()
        if body is None:
            return
        note = self._note_field(body, required=True)
        if note is _INVALID:
            return
        text_note = cast("str", note)

        # The event id, or 0 for "no such application": `_write` already uses None for "answered".
        def work(conn: Connection) -> int:
            if get_application(conn, application_id) is None:
                return 0
            return add_application_note(
                conn, application_id=application_id, note=text_note, source="web"
            )

        event_id = self._write(work)
        if event_id is None:
            return
        if event_id == 0:
            self._error(HTTPStatus.NOT_FOUND, "no such application")
            return
        self._json(HTTPStatus.OK, {"outcome": "noted", "event_id": event_id})

    def _note_field(self, body: dict[str, Any], *, required: bool) -> object:
        """The body's `note`, stripped, or None when it is absent and not required — or `_INVALID`
        once this has already answered with a 400.

        A blank note is absent, not an empty event: the ledger only records what was written."""
        raw = body.get("note")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if required:
                self._error(HTTPStatus.BAD_REQUEST, 'expected {"note": "<text>"}')
                return _INVALID
            return None
        if not isinstance(raw, str):
            self._error(HTTPStatus.BAD_REQUEST, "a note must be text")
            return _INVALID
        note = raw.strip()
        if len(note) > NOTE_MAX_CHARS:
            self._error(
                HTTPStatus.BAD_REQUEST, f"a note is at most {NOTE_MAX_CHARS} characters"
            )
            return _INVALID
        return note

    def _json_object(self) -> dict[str, Any] | None:
        """The request body as a JSON object, or None once this has already answered with a 4xx.

        The same bounds `_batch_ids` and `_followup_date` hold: a declared length is never trusted
        past `MAX_BODY_BYTES`, and an oversized body is not drained (HTTP/1.1 would read it as the
        next request line), so the connection is closed instead.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Content-Length is not a number")
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the body is too large")
            return None
        try:
            parsed = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "the body is not JSON")
            return None
        if not isinstance(parsed, dict):
            self._error(HTTPStatus.BAD_REQUEST, "expected a JSON object")
            return None
        return cast("dict[str, Any]", parsed)

    def _followup_json(self, on: date | None) -> None:
        """The one response shape both follow-up routes answer with.

        Shared rather than copied because the ECHO is the contract: the optimistic client renders
        the date the STORE holds rather than the one it sent, and two copies of that rule is how
        one route starts echoing the request instead.
        """
        self._json(
            HTTPStatus.OK,
            {
                "outcome": "follow_up_cleared" if on is None else "follow_up_set",
                "follow_up": None if on is None else on.isoformat(),
            },
        )

    def _followup_date(self) -> date | None:
        """`{"date": "YYYY-MM-DD"}` as a `date`, or None once this has already answered with a 4xx.

        Strict on purpose. `date.fromisoformat` accepts a `YYYY-MM-DDTHH:MM` instant in 3.11+, so
        the parsed value is compared back against its own `isoformat()`: a follow-up is a day, and
        an instant silently truncated to one is a different value from the one the caller sent.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Content-Length is not a number")
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            # Not drained, for the reason `_batch_ids` states: `protocol_version` is HTTP/1.1, so
            # an unread body is parsed as the next request line on a kept-alive connection.
            self.close_connection = True
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the body is too large")
            return None
        try:
            parsed = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "the body is not JSON")
            return None
        raw = parsed.get("date") if isinstance(parsed, dict) else None
        if not isinstance(raw, str):
            self._error(HTTPStatus.BAD_REQUEST, FOLLOWUP_DATE_REASON)
            return None
        try:
            on = date.fromisoformat(raw)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, FOLLOWUP_DATE_REASON)
            return None
        if on.isoformat() != raw:
            self._error(HTTPStatus.BAD_REQUEST, FOLLOWUP_DATE_REASON)
            return None
        window = timedelta(days=FOLLOWUP_MAX_DAYS)
        today = local_today()
        if not today - window <= on <= today + window:
            self._error(HTTPStatus.BAD_REQUEST, FOLLOWUP_RANGE_REASON)
            return None
        return on

    def _write(self, work: Callable[[Connection], _T]) -> _T | None:
        """The only write path. A bounded retry on a busy store, then 503 — never a five-second
        stall ending in a traceback.

        Returns None when it has already answered the request, so a caller can tell "answered"
        from "here is your result" without an exception crossing the handler boundary. A failure
        that is NOT contention re-raises: a schema fault is not something a retry can fix, and
        collapsing it into 503 would tell the owner to try again forever.

        IMMEDIATE at BEGIN (T134, F6): every route reads before it writes, and a DEFERRED
        read-then-write whose snapshot a run's commit invalidates fails with 517, which
        `busy_timeout` never waits on. Taking the write lock at BEGIN turns that into ordinary
        `SQLITE_BUSY`, which the busy handler waits out.
        """
        deps = self._deps
        self._require_current_store()
        for _attempt in range(WRITE_ATTEMPTS):
            engine = get_engine(deps.ctx.settings.data_dir, busy_timeout_ms=WRITE_BUSY_TIMEOUT_MS)
            try:
                with write_connection(engine) as conn, conn.begin():
                    result: _T = work(conn)
                    return result
            except OperationalError as exc:
                if not _is_locked(exc):
                    raise
            finally:
                engine.dispose()
        self._error(HTTPStatus.SERVICE_UNAVAILABLE, "the store is busy; try again")
        return None

    def _reconcile(self) -> None:
        """Move the lead's folder to the drain the database now says it belongs in.

        Reads the store only, so it runs on the read-only engine. Wrapped: the database is
        authoritative and the next sync fixes the filesystem, so a queue that cannot be reconciled
        must never turn a successful write into a failed request.
        """

        def work(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
            return {
                "moved": reconcile_queue(
                    conn, root=ctx.queue_root, owner_name=ctx.owner_name
                ).moved
            }

        try:
            self._read(work)
        except Exception:  # noqa: BLE001 - a filesystem hiccup must not fail a recorded decision
            return

    # -------------------------------------------------------------------------- static bundle

    def _static(self, method: str, path: str) -> None:
        if method != "GET":
            self._error(HTTPStatus.METHOD_NOT_ALLOWED, "the bundle is read-only")
            return
        root = static_root()
        if path in ("/", "/index.html"):
            self._file(root / "index.html", "text/html; charset=utf-8")
            return
        # Named explicitly rather than by widening `_ASSET`: Vite copies `public/` to the static
        # ROOT, not into `assets/`, and the closed character set that makes the asset route safe
        # is worth more than one extra branch. `.ico` is what a browser asks for without being
        # told to; answered with no content so the console stays clean.
        if path == "/favicon.svg":
            self._file(root / "favicon.svg", "image/svg+xml")
            return
        if path == "/favicon.ico":
            self._send(HTTPStatus.NO_CONTENT, b"", "image/svg+xml")
            return
        asset = _ASSET.match(path)
        # The name is matched against a closed character set with no separator in it, so no
        # traversal segment can be expressed; the containment assertion below is what catches a
        # future change to that pattern rather than trusting it forever.
        if asset is None or not _ASSET_NAME.match(asset.group(1)):
            self._error(HTTPStatus.NOT_FOUND, "not a route")
            return
        target = (root / "assets" / asset.group(1)).resolve()
        if not target.is_relative_to(root.resolve()):
            self._error(HTTPStatus.FORBIDDEN, "outside the bundle")
            return
        guessed, _encoding = mimetypes.guess_type(target.name)
        self._file(target, guessed or "application/octet-stream")

    def _file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self._error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "the web bundle is not built; run `make web` in a source checkout",
            )
            return
        self._send(HTTPStatus.OK, body, content_type)

    # ------------------------------------------------------------------------------ responding

    def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        self._send(status, _json_bytes(payload), JSON_TYPE)

    def _error(self, status: HTTPStatus, reason: str) -> None:
        """A JSON error, never `send_error`'s HTML page — which echoes the request path into a
        document and would be a reflection sink on a surface whose whole defence is that no
        untrusted page gets to make requests here."""
        self._json(status, {"error": reason})

    def _send(
        self,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, allow_nan=False).encode("utf-8")


def _require_current_store(deps: ServerDeps) -> None:
    """Refuse, by name, a store the next run has not yet upgraded to this code's schema.

    Before the caller opens its own connection, never on it: see `require_current_schema`.
    """
    require_current_schema(
        deps.ctx.settings.data_dir, deps.schema_chain, busy_timeout_ms=READ_BUSY_TIMEOUT_MS
    )


def _read_store(deps: ServerDeps, work: Any) -> dict[str, Any]:
    """Run one read-only unit of work on a read-only connection of its own.

    The engine is disposed on the way out. An engine holds a connection pool, and one per
    request that is never disposed is one leaked SQLite handle per page load.
    """
    _require_current_store(deps)
    engine = get_readonly_engine(deps.ctx.settings.data_dir, busy_timeout_ms=READ_BUSY_TIMEOUT_MS)
    try:
        with engine.connect() as conn:
            result: dict[str, Any] = work(conn, deps.ctx)
            return result
    finally:
        engine.dispose()


def _queue_answer(deps: ServerDeps) -> QueueAnswer:
    payload, past_limit = _read_store(
        deps, lambda conn, ctx: {"answer": queue_and_limits(conn, ctx)}
    )["answer"]
    return QueueAnswer(_json_bytes(payload), past_limit)


def _is_locked(exc: OperationalError) -> bool:
    """A busy or locked store, by SQLite result code rather than by message prose."""
    return getattr(exc.orig, "sqlite_errorcode", None) in (
        SQLITE_BUSY,
        SQLITE_LOCKED,
        SQLITE_BUSY_SNAPSHOT,
    )


def _disposition(filename: str) -> str:
    """`inline` plus both filename forms.

    Slugging preserves non-ASCII letters, so a real title can produce a name no HTTP header can
    carry in a quoted string. RFC 5987's `filename*` carries the real one and the ASCII `filename`
    is the fallback for anything that does not implement it.
    """
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace('"', "_")
    return f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


def prime_queue(ctx: ApiContext) -> None:
    """Reconcile and then sync the queue once, at start-up (design §4.3).

    Both read the database and write only the queue root, so they run on the read-only engine.
    Reconcile first: a folder sitting in the wrong drain has to be classified before sync decides
    whether it needs creating, or sync would build a second folder beside the misplaced one. Both
    run under one lock hold on one snapshot (`refresh_queue`), so a web action cannot land between
    them and be undone by the sync half.

    Every failure is swallowed, exactly as the run hook swallows it. The page reads the database,
    not the folders, so a queue that cannot be written is a degraded convenience and never a
    reason to refuse to serve.
    """
    engine: Engine | None = None
    try:
        engine = get_readonly_engine(ctx.settings.data_dir, busy_timeout_ms=READ_BUSY_TIMEOUT_MS)
        refresh_queue(engine, root=ctx.queue_root, owner_name=ctx.owner_name)
    except Exception:  # noqa: BLE001 - a queue failure must never stop the server from serving
        return
    finally:
        if engine is not None:
            engine.dispose()


def code_fingerprint(package: Path | None = None) -> str:
    """A digest of every `.py` file under the installed package — path, size and mtime.

    It moves when a merge, a pull or a branch switch rewrites the source under an editable install,
    which is the skew a running viewer cannot otherwise see in itself: it keeps serving the Python
    it imported at startup while the bundle it serves is read from disk per request. An installed
    wheel never changes under the process, so there it never moves.
    """
    root = Path(str(files("boardwatch"))) if package is None else package
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        try:
            stat = path.stat()
        except OSError:
            # A file deleted mid-walk is itself a change; leaving it out of the digest records it.
            continue
        digest.update(f"{path.relative_to(root)}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def bundle_entry() -> str | None:
    """The entry script the index document on disk names, or None when there is no bundle."""
    try:
        document = (static_root() / "index.html").read_text(encoding="utf-8")
    except OSError:
        return None
    found = _ENTRY_SCRIPT.search(document)
    return None if found is None else found.group(1)


def viewer_proof(token: str, nonce: str, authority: str, ctx: ApiContext) -> str:
    """HMAC over a probe's nonce, the listener's OWN bound authority and the store it serves.

    The authority is the one the server bound, never one a request named, so a listener on another
    port cannot relay a real viewer's answer as its own. The store and both roots are in it so a
    viewer of a different store does not pass as the one asked for: reusing it would write the
    reader's decisions into the wrong store.
    """
    message = "\0".join(
        (
            "boardwatch-viewer",
            nonce,
            authority,
            # The database file exactly as `get_readonly_engine` opens it — not a path re-derived
            # from the setting, which can differ (a literal `~` is not expanded there).
            str((Path(ctx.settings.data_dir) / DB_FILENAME).resolve()),
            str(ctx.out_root),
            str(ctx.queue_root),
        )
    )
    return hmac.new(token.encode(), message.encode(), hashlib.sha256).hexdigest()


def viewer_answers(host: str, port: int, token: str, ctx: ApiContext) -> bool:
    """Whether `host:port` is held by this owner's viewer of THIS store — proved, not claimed.

    The probe never sends the token. Loopback is reachable from every local account, so whatever
    holds the port may not be the owner's, and a token sent to it would be a token given away. The
    listener instead answers a fresh nonce with `viewer_proof`, which only a holder of the token
    serving the same store at that authority can produce. Anything else — another program, a
    viewer of another store, an older viewer with no `/api/hello`, a non-HTTP greeting — is no.
    """
    nonce = secrets.token_hex(16)
    connection = http.client.HTTPConnection(host, port, timeout=2)
    try:
        connection.request("GET", f"/api/hello?nonce={nonce}", headers={"Host": f"{host}:{port}"})
        response = connection.getresponse()
        # The real viewer answers with a Content-Length and never chunks. A chunked reply is
        # refused BEFORE any body is read: a chunk size the client accepts as negative reads to
        # EOF, which a hostile listener can make endless. Otherwise the read is capped in bytes.
        if response.status != HTTPStatus.OK or response.chunked:
            return False
        proof = json.loads(response.read(_HELLO_MAX_BYTES)).get("proof")
    except (OSError, http.client.HTTPException, ValueError, AttributeError, RecursionError):
        return False
    finally:
        connection.close()
    # Shape-checked before the comparison: `compare_digest` raises on a non-ASCII str.
    if not isinstance(proof, str) or not _PROOF.fullmatch(proof):
        return False
    return hmac.compare_digest(proof, viewer_proof(token, nonce, f"{host}:{port}", ctx))


def build_server(*, ctx: ApiContext, token: str, host: str, port: int) -> ReviewServer:
    """Bind the review server, or refuse. Raises `NonLoopbackBindError` for a non-loopback host."""
    if not static_root().is_dir():
        raise BundleMissingError(
            f"no web bundle at {static_root()}: run `make web` in a source checkout, or "
            "reinstall boardwatch"
        )
    return ReviewServer((host, port), ctx=ctx, token=token)


__all__ = [
    "CONTENT_SECURITY_POLICY",
    "LOOPBACK_ADDRESSES",
    "TOKEN_FILENAME",
    "TOKEN_MODE",
    "BundleMissingError",
    "NonLoopbackBindError",
    "ReviewHandler",
    "ReviewServer",
    "ServerDeps",
    "build_server",
    "bundle_entry",
    "code_fingerprint",
    "load_or_create_token",
    "prime_queue",
    "static_root",
    "viewer_answers",
    "viewer_proof",
]
