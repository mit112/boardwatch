"""install-smoke reaches the commands a release is installed for, from the wheel it would publish.

`--help` on the root command proves the package imports. It does not prove the MCP server answers
an assistant, or that the board catalog, package data a wheel can silently drop, is in the wheel.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "install-smoke.yml"
WHEEL = "--from dist/boardwatch-*.whl"


def _wheel_steps() -> list[dict[str, Any]]:
    """The steps that run the freshly built wheel, on every trigger (a PR included)."""
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps: list[dict[str, Any]] = doc["jobs"]["smoke"]["steps"]
    return [s for s in steps if WHEEL in s.get("run", "") and "if" not in s]


def _wheel_script() -> str:
    return "\n".join(s["run"] for s in _wheel_steps())


def test_the_mcp_server_answers_a_tool_listing_from_the_wheel() -> None:
    script = _wheel_script()
    assert "boardwatch mcp" in script or " mcp " in script
    assert '"method":"initialize"' in script
    assert '"method":"tools/list"' in script
    # The listing is read, not just produced: a server that prints nothing must fail the job.
    assert "skill_gaps" in script


def test_gaps_runs_from_the_wheel() -> None:
    assert "gaps --help" in _wheel_script()


def test_the_bundled_catalog_is_searched_from_the_wheel() -> None:
    """A curated hit proves nothing about the catalog: the step must find a CATALOG board, and the
    note `companies search` prints only beside catalog hits is what says it did."""
    script = _wheel_script()
    assert "companies search" in script
    assert "Catalog boards were live" in script


def test_the_wheel_steps_fail_on_a_failed_command_inside_a_pipe() -> None:
    """GitHub runs a bare `run:` as `bash -e`, without pipefail: `bw mcp | ...` would hide a crash."""
    for step in _wheel_steps():
        if "|" in step["run"]:
            assert step.get("shell") == "bash", step.get("name")
