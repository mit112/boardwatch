"""`boardwatch mcp` — serve the read-only tools to an assistant over stdio (T390, D-739).

The assistant starts this command and talks to it on stdin and stdout; nobody types into it. It
resolves settings and nothing else: every tool opens the store itself, read-only, through
`mcp.tools.call_tool`, so the command never creates, migrates or changes a store.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from boardwatch.cli.run_cmd import DEFAULT_OUT_ROOT
from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext
from boardwatch.delivery.queue import DEFAULT_QUEUE_ROOT
from boardwatch.mcp.server import claim_stdout, serve


def mcp(
    ctx: typer.Context,
    out_root: Path = typer.Option(  # noqa: B008
        DEFAULT_OUT_ROOT, "--out-root", help="Where runs wrote their PDFs and funnel artifacts."
    ),
    queue_root: Path = typer.Option(  # noqa: B008
        DEFAULT_QUEUE_ROOT, "--queue-root", help="The delivery queue's own root."
    ),
) -> None:
    """Serve boardwatch's read-only tools to your assistant (MCP over stdio)."""
    settings = load_settings(data_dir=ctx.obj)
    api_ctx = ApiContext(
        settings=settings,
        out_root=out_root.expanduser().resolve(),
        queue_root=queue_root.expanduser().resolve(),
        # Only the web app's download filename reads it, and no tool downloads.
        owner_name="",
        platform=sys.platform,
    )
    out = claim_stdout()
    print("boardwatch mcp: serving on stdio", file=sys.stderr)
    # A client stops the server by closing stdin, which ends `serve`.
    with out:
        serve(api_ctx, sys.stdin.buffer, out)
