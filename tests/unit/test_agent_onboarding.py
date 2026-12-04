"""T391: `guide --agent`, the Claude Code plugin, and the MCP registry entry.

Expected values come from the ticket and the published formats (Claude Code's plugin manifest
and marketplace, the registry's 2025-12-11 `server.json` schema, both read on 2026-12-04), and
from `pyproject.toml`, never from the code under test. Each test that defends a rule names the
mutation it was watched failing against.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from boardwatch.cli import guide_cmd
from boardwatch.cli.app import app
from boardwatch.cli.guide_cmd import ENTRIES, Entry, leaf_commands, migrates, render_agent_brief

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "integrations" / "claude-code"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

#: The registry schema this entry was written against, fetched at build time (2026-12-04).
SERVER_SCHEMA = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"

runner = CliRunner()


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_list(brief: str) -> list[str]:
    tail = brief.split("These commands write the store", 1)[1]
    return [
        line.strip().removeprefix("boardwatch ")
        for line in tail.splitlines()
        if line.startswith("  boardwatch ")
    ]


# ------------------------------------------------------------------------------ guide --agent


def test_the_brief_names_every_command_that_writes_the_store_and_no_other() -> None:
    """A command writes the store when its entry says `writes store`, or when it migrates on
    open (the guide's own rule). Mutation watched failing: listing only the `writes store`
    entries (the migrating `reads store` commands go missing)."""
    expected = set()
    for name, command in leaf_commands(app):
        entry = ENTRIES[name]
        migrating = migrates(command) if entry.migrates is None else entry.migrates
        if "writes store" in entry.effects or migrating:
            expected.add(name)
    listed = _write_list(render_agent_brief(app))
    assert set(listed) == expected
    assert len(listed) == len(set(listed))
    # By the ticket and the entries' own text, independent of the rule above.
    assert {"init", "scan", "top", "run", "doctor"} <= set(listed)
    # Labelled `reads store`, and they open the default context, which migrates.
    assert {"profile show", "companies list", "track list"} <= set(listed)
    assert not {"gaps", "mcp", "guide", "skill", "arming"} & set(listed)


def test_the_brief_follows_the_entries_rather_than_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation watched failing: a hand-kept list of writers in the brief. An entry that starts
    writing (and one that stops) moves in or out of the list with no other change."""
    monkeypatch.setitem(ENTRIES, "gaps", Entry(("writes store",), "x", migrates=False))
    monkeypatch.setitem(ENTRIES, "digest", Entry(("reads store",), "x", migrates=False))
    listed = _write_list(render_agent_brief(app))
    assert "gaps" in listed
    assert "digest" not in listed


def test_each_step_is_a_command_with_its_effects_in_the_ticket_order() -> None:
    brief = render_agent_brief(app)
    steps = [name for name, _ in guide_cmd.AGENT_STEPS]
    # The ticket's walk; `doctor` follows `init` because it stops at "schema: ABSENT" before.
    assert steps == ["init", "doctor", "scan", "top", "tailor init", "run", "web", "mcp"]
    leaves = dict(leaf_commands(app))
    for number, name in enumerate(steps, start=1):
        assert name in leaves
        assert f"{number}. boardwatch {name}" in brief
        assert f"effect: {', '.join(ENTRIES[name].effects)}" in brief


def test_the_brief_says_what_never_to_invent_and_what_never_to_paste() -> None:
    brief = " ".join(render_agent_brief(app).split())
    for phrase in (
        "pipx install boardwatch",
        "Never invent a profile fact",
        "work-authorization",
        "The person writes the YAML's content",
        "Never pipe answers into it",
        "Never write a name, a contact line, a school, a degree",
        "claude mcp add boardwatch -- boardwatch mcp",
        "Never paste their text",
        "boardwatch guide",
    ):
        assert phrase in brief, phrase


def test_guide_agent_prints_the_brief() -> None:
    result = runner.invoke(app, ["guide", "--agent"])
    assert result.exit_code == 0, result.output
    assert result.output == render_agent_brief(app) + "\n"


def test_the_readme_hands_an_agent_the_one_line() -> None:
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert (
        "Install boardwatch with `pipx install boardwatch`, then run `boardwatch guide --agent` "
        "and follow it."
    ) in readme


# ----------------------------------------------------------------------------- the plugin


def test_the_plugin_files_parse_and_agree() -> None:
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    marketplace = _json(ROOT / ".claude-plugin" / "marketplace.json")
    servers = _json(PLUGIN / ".mcp.json")["mcpServers"]

    assert manifest["name"] == "boardwatch"
    assert manifest["version"] == PYPROJECT["version"]
    assert manifest["license"] == PYPROJECT["license"]
    (entry,) = marketplace["plugins"]
    assert entry["name"] == manifest["name"]  # the docs: keep the two names the same
    assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()
    assert servers == {"boardwatch": {"command": "boardwatch", "args": ["mcp"]}}
    assert "mcp" in dict(leaf_commands(app))
    assert PYPROJECT["scripts"]["boardwatch"] == "boardwatch.cli.app:app"


def test_the_skill_has_the_frontmatter_claude_code_reads() -> None:
    text = (PLUGIN / "skills" / "boardwatch" / "SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert match is not None
    fields = dict(line.split(": ", 1) for line in match.group(1).splitlines())
    assert fields["name"] == "boardwatch"
    assert 0 < len(fields["description"]) <= 1536  # the listing's truncation point
    body = " ".join(text.split())
    assert "Never state that the person holds a skill" in body
    assert "untrusted_fields" in body


# ------------------------------------------------------------------------- the registry entry


def test_server_json_matches_the_2025_12_11_registry_schema() -> None:
    """The fields the schema requires, by hand: the dev environment has no JSON Schema
    validator, and adding one for one file is not worth the dependency."""
    server = _json(ROOT / "server.json")
    assert server["$schema"] == SERVER_SCHEMA
    for field in ("name", "description", "version"):
        assert server[field], field
    assert re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", server["name"])
    assert 1 <= len(server["description"]) <= 100
    assert server["version"] == PYPROJECT["version"]
    assert server["repository"]["source"] == "github"
    assert server["repository"]["url"].startswith("https://github.com/")
    (package,) = server["packages"]
    assert package["registryType"] == "pypi"
    assert package["registryBaseUrl"] == "https://pypi.org"
    assert package["identifier"] == PYPROJECT["name"]
    assert package["version"] == PYPROJECT["version"]
    assert package["transport"] == {"type": "stdio"}
    assert package["packageArguments"] == [{"type": "positional", "value": "mcp"}]


def test_the_readme_proves_the_pypi_package_belongs_to_the_registry_name() -> None:
    """The registry checks for `mcp-name: <name>` in the README PyPI shows."""
    server = _json(ROOT / "server.json")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {server['name']} -->" in readme
    assert PYPROJECT["readme"] == "README.md"
