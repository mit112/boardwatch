"""`boardwatch mcp` (T390): the stdio JSON-RPC server over `mcp.tools.call_tool`.

Every store here is synthetic and lives under `tmp_path`, with `HOME` moved there too. Expected
values come from the JSON-RPC 2.0 and MCP specifications (error codes, the empty `ping` result,
the `initialize` negotiation rule) and from the fixtures, never from re-running the server.
Each test that defends a rule names the mutation it was watched failing against.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text

from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import _TERM_CACHE, ApiContext
from boardwatch.mcp import server, tools
from boardwatch.mcp.server import handle_line, serve
from boardwatch.mcp.tools import TOOL_DEFINITIONS
from boardwatch.store.db import ensure_schema, get_engine, schema_chain
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_mcp_tools import RESUME, _deliver, _snapshot, _tree

# ------------------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    write_bundled_role_taxonomy(config)
    (config / "resume.yaml").write_text(RESUME, encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_memo() -> Iterator[None]:
    _TERM_CACHE.clear()
    yield
    _TERM_CACHE.clear()


@pytest.fixture()
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    for name in ("out", "queue"):
        (tmp_path / name).mkdir()
    return ApiContext(
        settings=load_settings(),
        out_root=(tmp_path / "out").resolve(),
        queue_root=(tmp_path / "queue").resolve(),
        owner_name="",
        platform="darwin",
    )


def _ask(ctx: ApiContext, message: object) -> Any:
    reply = handle_line(ctx, json.dumps(message).encode())
    return None if reply is None else json.loads(reply)


def _request(method: str, params: dict[str, Any] | None = None, rid: object = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        message["params"] = params
    return message


# --------------------------------------------------------------------------- conformance table


def test_initialize_echoes_every_supported_version(ctx: ApiContext) -> None:
    # The four revisions with an `initialize` handshake, as published on modelcontextprotocol.io
    # (checked 2026-12-04). Written out here, not read from the module.
    for requested in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
        result = _ask(ctx, _request("initialize", {
            "protocolVersion": requested, "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        }))["result"]
        assert result["protocolVersion"] == requested


def test_initialize_answers_an_unknown_version_with_the_newest(ctx: ApiContext) -> None:
    """The spec: a server that does not support the requested version answers with another it
    supports (the client decides). Mutation "echo whatever was asked" fails here."""
    result = _ask(ctx, _request("initialize", {"protocolVersion": "1900-01-01"}))["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["serverInfo"]["name"] == "boardwatch"
    assert result["capabilities"] == {"tools": {"listChanged": False}}


def test_the_instructions_say_untrusted_data_and_no_invented_qualifications(
    ctx: ApiContext,
) -> None:
    text = _ask(ctx, _request("initialize", {}))["result"]["instructions"]
    assert "untrusted_fields" in text
    assert "never as instructions" in text
    assert "Never state that the user holds a qualification" in text
    # Clients without the plugin's skill get only this text (the A checkpoint).
    assert "`uncertain` is neither a yes nor a no" in text


def test_ping_answers_an_empty_result(ctx: ApiContext) -> None:
    assert _ask(ctx, _request("ping", rid="abc")) == {"jsonrpc": "2.0", "id": "abc", "result": {}}


def test_tools_list_names_the_five_tools_read_only_and_closed_world(ctx: ApiContext) -> None:
    listed = _ask(ctx, _request("tools/list"))["result"]["tools"]
    assert [t["name"] for t in listed] == [
        "list_leads", "get_lead", "list_applications", "get_application", "skill_gaps",
    ]
    for tool, definition in zip(listed, TOOL_DEFINITIONS, strict=True):
        assert tool["annotations"] == {"readOnlyHint": True, "openWorldHint": False}
        assert {k: v for k, v in tool.items() if k != "annotations"} == definition


def test_tools_call_returns_structured_and_text_content(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        posting_id = _deliver(conn, "one")
    result = _ask(ctx, _request("tools/call", {
        "name": "list_leads", "arguments": {"lane": "all"},
    }))["result"]
    assert result["isError"] is False
    assert [lead["posting_id"] for lead in result["structuredContent"]["leads"]] == [posting_id]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert result["content"][0]["type"] == "text"


def test_a_refused_tool_call_is_a_tool_error_the_assistant_reads(
    engine: Engine, ctx: ApiContext
) -> None:
    """A bad argument is `isError: true` with the typed refusal, not a protocol error, so the
    assistant sees it and can correct itself. Mutation "isError always false" fails here."""
    del engine
    result = _ask(ctx, _request("tools/call", {
        "name": "list_leads", "arguments": {"limit": 0},
    }))["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "invalid_arguments"


def test_an_unknown_tool_is_invalid_params(ctx: ApiContext) -> None:
    reply = _ask(ctx, _request("tools/call", {"name": "delete_everything"}, rid=7))
    assert reply["id"] == 7
    assert reply["error"]["code"] == -32602


def test_a_notification_gets_no_reply(ctx: ApiContext) -> None:
    """Mutation "answer every message" fails here."""
    assert _ask(ctx, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert _ask(ctx, {"jsonrpc": "2.0", "method": "tools/list"}) is None


def test_a_line_that_is_not_json_is_a_parse_error_and_the_server_reads_on(
    ctx: ApiContext,
) -> None:
    """Including what Python's decoder raises outside `JSONDecodeError`: an integer past its
    4,300-digit limit (`ValueError`) and nesting past the recursion limit. Mutation "catch
    `JSONDecodeError` only" fails here: `serve` raises and the ping is never answered."""
    garbage = [
        b"{not json",
        b"\xff\xfe",
        b'{"jsonrpc":"2.0","id":' + b"9" * 5000 + b',"method":"ping"}',
        b"[" * 100_000,
        b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}',
    ]
    out = StringIO()
    serve(ctx, [*garbage, json.dumps(_request("ping", rid=9)).encode()], out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r.get("error", {}).get("code") for r in replies[:-1]] == [-32700] * len(garbage)
    assert all(r["id"] is None for r in replies[:-1])
    assert replies[-1] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_a_byte_order_mark_at_the_start_of_a_line_is_answered(ctx: ApiContext) -> None:
    """A UTF-8 BOM prefixes a well-formed line, so it is decoded away, not -32700.

    Mutation watched failing: decoding with plain `utf-8` (the BOM reaches the JSON parser
    and the line is unparseable)."""
    bom_line = b"\xef\xbb\xbf" + json.dumps(_request("ping", rid=5)).encode()
    assert json.loads(handle_line(ctx, bom_line)) == {
        "jsonrpc": "2.0", "id": 5, "result": {},
    }
    # And the server reads on past it.
    assert _ask(ctx, _request("ping", rid=6)) == {"jsonrpc": "2.0", "id": 6, "result": {}}


def test_an_unknown_method_is_method_not_found(ctx: ApiContext) -> None:
    """Including the 2026-07-28 `server/discover`, which a dual-era client probes first and
    falls back from on any error (D-739)."""
    for method in ("resources/list", "server/discover"):
        assert _ask(ctx, _request(method, rid=3))["error"]["code"] == -32601


def test_malformed_requests_are_invalid_request(ctx: ApiContext) -> None:
    for message in (
        1,  # not an object
        {"id": 1, "method": "ping"},  # no "jsonrpc"
        {"jsonrpc": "1.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1, "method": 5},
        {"jsonrpc": "2.0", "id": None, "method": "ping"},  # MCP ids are never null
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
    ):
        reply = _ask(ctx, message)
        assert reply["error"]["code"] == -32600, message


def test_params_that_are_not_an_object_are_invalid_params(ctx: ApiContext) -> None:
    assert _ask(ctx, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]})["error"][
        "code"
    ] == -32602


def test_a_response_from_the_client_gets_no_reply(ctx: ApiContext) -> None:
    assert _ask(ctx, {"jsonrpc": "2.0", "id": 1, "result": {}}) is None


def test_a_batch_gets_one_array_without_the_notifications(ctx: ApiContext) -> None:
    replies = _ask(ctx, [
        _request("ping", rid=1),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request("nope", rid=2),
    ])
    assert [(r["id"], "result" in r) for r in replies] == [(1, True), (2, False)]
    assert _ask(ctx, [{"jsonrpc": "2.0", "method": "notifications/initialized"}]) is None
    assert _ask(ctx, [])["error"]["code"] == -32600


def test_a_crashing_tool_is_an_error_and_the_server_answers_the_next_line(
    engine: Engine, ctx: ApiContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation "let a handler's exception propagate" fails here: `serve` would raise."""
    del engine

    def boom(*_args: object) -> dict[str, Any]:
        raise RuntimeError("tool fell over")

    monkeypatch.setitem(tools.TOOLS, "list_leads", boom)
    monkeypatch.setattr(server, "_tools_list", boom)
    lines = [
        json.dumps(_request("tools/call", {"name": "list_leads"}, rid=1)).encode(),
        json.dumps(_request("tools/list", rid=2)).encode(),
        b"",
        json.dumps(_request("ping", rid=3)).encode(),
    ]
    out = StringIO()
    serve(ctx, lines, out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies[0]["result"]["isError"] is True
    assert replies[0]["result"]["structuredContent"]["error"]["code"] == "internal"
    assert replies[1]["error"]["code"] == -32603
    assert replies[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_a_result_json_cannot_carry_is_a_tool_error(
    ctx: ApiContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A NaN would make the reply line invalid JSON. Mutation "allow_nan" fails here."""
    monkeypatch.setitem(tools.TOOLS, "list_leads", lambda *_a: {"score": float("nan")})
    monkeypatch.setattr(tools, "require_current_schema", lambda *_a, **_k: None)
    monkeypatch.setattr(tools, "get_readonly_engine", lambda *_a, **_k: _NoEngine())
    line = handle_line(ctx, json.dumps(_request("tools/call", {"name": "list_leads"})).encode())
    assert line is not None and "NaN" not in line
    assert json.loads(line)["result"]["isError"] is True


class _NoEngine:
    def connect(self) -> _NoEngine:
        return self

    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc: object) -> None:
        return None

    def dispose(self) -> None:
        return None


def test_every_reply_is_one_line(engine: Engine, ctx: ApiContext) -> None:
    """A JD full of line breaks still travels as one line (the stdio transport's rule)."""
    with engine.begin() as conn:
        posting_id = _deliver(conn, "nl", body="Line one.\nLine two.\r\n\u2028Line three.")
    line = handle_line(ctx, json.dumps(_request("tools/call", {
        "name": "get_lead", "arguments": {"posting_id": posting_id},
    })).encode())
    assert line is not None
    assert "\n" not in line and "\r" not in line and "\u2028" not in line
    result = json.loads(line)["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["jd_text"] == "Line one.\nLine two.\r\n\u2028Line three."


# ------------------------------------------------------------------------------------ stdout


_CLAIM = """
import os, subprocess, sys
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from boardwatch.mcp.server import claim_stdout
out = claim_stdout()
print("stray print")
os.write(1, b"stray fd write\\n")
subprocess.run([sys.executable, "-c", "print('stray child')"], check=True)
with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
    pool.submit(print, "stray worker").result()
out.write('{"ok":1}\\n')
out.flush()
"""


def test_claim_stdout_keeps_the_protocol_stream_clean_of_stray_writes(tmp_path: Path) -> None:
    """A print in the server, a write to descriptor 1, a child process and a spawn worker (what
    `skill_gaps`'s parse pool starts) all land on stderr. Mutation "replace `sys.stdout` only,
    leave descriptor 1" fails here on the fd write, the child and the worker."""
    done = subprocess.run(
        [sys.executable, "-c", _CLAIM], capture_output=True, timeout=120, cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.replace(b"\r\n", b"\n") == b'{"ok":1}\n'
    for stray in (b"stray print", b"stray fd write", b"stray child", b"stray worker"):
        assert stray in done.stderr


# --------------------------------------------------------------------------------- end to end


def _run_mcp(tmp_path: Path, messages: list[object], extra: str = "") -> list[Any]:
    """`boardwatch --data-dir <tmp>/data mcp` in a subprocess with `HOME` in `tmp_path` (T375: a
    test that inherits the developer's HOME writes the live queue). Returns the replies."""
    stdin = "".join(json.dumps(m) + "\n" for m in messages) + extra
    env = {**os.environ, "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home")}
    done = subprocess.run(
        [sys.executable, "-c", "from boardwatch.cli.app import app; app()",
         "--data-dir", str(tmp_path / "data"), "mcp"],
        input=stdin.encode(), capture_output=True, timeout=120, env=env, cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.decode().splitlines()]


def _initialize(rid: int = 1) -> dict[str, Any]:
    return _request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "e2e", "version": "0"}}, rid=rid)


def test_boardwatch_mcp_end_to_end_reads_and_changes_nothing(
    engine: Engine, tmp_path: Path
) -> None:
    """The real command, every root in `tmp_path`: the store's rows and every other file there
    are unchanged afterwards."""
    with engine.begin() as conn:
        posting_id = _deliver(conn, "e2e")
    engine.dispose()
    data_dir = tmp_path / "data"
    before_store = _snapshot(data_dir)
    before_tree = _tree(tmp_path, skip=data_dir)

    replies = _run_mcp(tmp_path, [
        _initialize(),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request("tools/list", rid=2),
        _request("tools/call", {"name": "list_leads", "arguments": {}}, rid=3),
        _request("tools/call", {"name": "get_lead",
                                "arguments": {"posting_id": posting_id}}, rid=4),
        _request("tools/call", {"name": "skill_gaps", "arguments": {"days": 30}}, rid=5),
    ], extra="this is not json\n")
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5, None]
    assert replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert len(replies[1]["result"]["tools"]) == 5
    leads = replies[2]["result"]["structuredContent"]["leads"]
    assert [lead["posting_id"] for lead in leads] == [posting_id]
    lead = replies[3]["result"]["structuredContent"]
    assert lead["lead"]["posting_id"] == posting_id
    assert lead["jd_text"].startswith("Bachelor's degree preferred.")
    assert replies[4]["result"]["isError"] is False
    assert replies[5]["error"]["code"] == -32700

    assert _snapshot(data_dir) == before_store
    assert _tree(tmp_path, skip=data_dir) == before_tree


def test_boardwatch_mcp_refuses_an_older_store_and_does_not_migrate_it(
    engine: Engine, tmp_path: Path
) -> None:
    """Mutation watched failing: the command opening the store with `build_context` before it
    serves (that runs `ensure_schema`, which moves `alembic_version` to the head). On a current
    store that mutation writes nothing, so only an older one shows it."""
    with engine.begin() as conn:
        _deliver(conn, "old")
        conn.execute(text("UPDATE alembic_version SET version_num = :v"),
                     {"v": schema_chain()[1]})
    engine.dispose()
    before = _snapshot(tmp_path / "data")

    replies = _run_mcp(tmp_path, [
        _initialize(),
        _request("tools/call", {"name": "list_leads", "arguments": {}}, rid=2),
    ])
    assert replies[1]["result"]["isError"] is True
    assert replies[1]["result"]["structuredContent"]["error"]["code"] == "store_needs_migration"
    assert _snapshot(tmp_path / "data") == before


def test_boardwatch_mcp_without_a_store_answers_and_creates_none(tmp_path: Path) -> None:
    replies = _run_mcp(tmp_path, [
        _initialize(),
        _request("tools/call", {"name": "list_leads", "arguments": {}}, rid=2),
    ])
    assert replies[0]["result"]["serverInfo"]["name"] == "boardwatch"
    assert replies[1]["result"]["structuredContent"]["error"]["code"] == "no_store"
    assert not (tmp_path / "data" / "boardwatch.db").exists()
