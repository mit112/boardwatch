"""The `ci` job's truth table, run against the script ci.yml actually contains.

`ci` is the one required check, so what it accepts is what can merge and what main reports as
green. A push may now skip the Ubuntu shards (tools/ci_skip.py), and the only safe reading of
that skip is the narrow one: green ONLY on a push whose plan said skip, and a failure for every
other skip, on every other event. The script is extracted from ci.yml rather than copied, so an
edit to the workflow is what these cases test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

CI_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
NEEDS = (
    "plan",
    "test-ubuntu",
    "test-macos",
    "test-windows",
    "lint",
    "type",
    "shard-audit",
    "coverage",
    "gitleaks",
    "perf",
    "generalization",
    "web-bundle",
    "web-e2e",
)
UBUNTU = {"test-ubuntu": "skipped", "shard-audit": "skipped", "coverage": "skipped"}
NIGHTLY_ONLY = {"test-macos": "skipped", "test-windows": "skipped"}
# What a healthy run of each event skips by design.
BY_DESIGN: dict[str, dict[str, str]] = {
    "pull_request": NIGHTLY_ONLY,
    "push": NIGHTLY_ONLY,
    "schedule": {},
    "workflow_dispatch": {},
}


def _jobs() -> Any:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]


def _aggregate_step() -> Any:
    [step] = _jobs()["ci"]["steps"]
    return step


def _script() -> str:
    run: str = _aggregate_step()["run"]
    start = run.index("<<'PY'\n") + len("<<'PY'\n")
    return run[start : run.index("\nPY", start)]


def _aggregate(event: str, skip: str, **overrides: str) -> subprocess.CompletedProcess[str]:
    results = {name: "success" for name in NEEDS} | BY_DESIGN[event] | overrides
    needs = {name: {"result": result, "outputs": {}} for name, result in results.items()}
    env = {
        **os.environ,
        "RESULTS": json.dumps(needs),
        "EVENT": event,
        "SKIP_UBUNTU_TESTS": skip,
    }
    return subprocess.run(
        [sys.executable, "-c", _script()], env=env, capture_output=True, text=True, check=False
    )


def test_the_aggregate_needs_exactly_the_jobs_this_table_covers() -> None:
    assert tuple(_jobs()["ci"]["needs"]) == NEEDS


def test_the_skip_reaches_the_aggregate_from_the_plan_job() -> None:
    assert (
        _aggregate_step()["env"]["SKIP_UBUNTU_TESTS"]
        == "${{ needs.plan.outputs.skip_ubuntu_tests }}"
    )


@pytest.mark.parametrize("job", ["test-macos", "test-windows"])
def test_macos_and_windows_run_nightly_and_on_demand_only(job: str) -> None:
    """T461: GitHub often has no macOS machine, and a job that never started fails its whole run."""
    assert _jobs()[job]["if"] == (
        "${{ github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' }}"
    )


@pytest.mark.parametrize(
    ("event", "skip", "overrides"),
    [
        ("pull_request", "false", {}),
        ("push", "false", {}),
        ("push", "true", UBUNTU),
        ("schedule", "false", {}),
        ("workflow_dispatch", "false", {}),
    ],
)
def test_passes(event: str, skip: str, overrides: dict[str, str]) -> None:
    done = _aggregate(event, skip, **overrides)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(
    ("event", "skip", "overrides", "problem"),
    [
        ("pull_request", "false", {"test-macos": "success"}, "test-macos: expected 'skipped'"),
        ("push", "false", {"test-macos": "success"}, "test-macos: expected 'skipped'"),
        ("push", "false", {"test-windows": "success"}, "test-windows: expected 'skipped'"),
        # A nightly whose macOS or Windows jobs failed, never started or were skipped is no pass.
        ("schedule", "false", {"test-macos": "failure"}, "test-macos: expected 'success'"),
        ("schedule", "false", {"test-macos": "abandoned"}, "test-macos: expected 'success'"),
        ("schedule", "false", {"test-macos": "cancelled"}, "test-macos: expected 'success'"),
        ("schedule", "false", {"test-macos": "skipped"}, "test-macos: expected 'success'"),
        ("workflow_dispatch", "false", {"test-macos": "abandoned"}, "test-macos: expected"),
        ("schedule", "false", {"test-windows": "skipped"}, "test-windows: expected 'success'"),
        ("schedule", "false", {"test-windows": "abandoned"}, "test-windows: expected 'success'"),
        ("push", "false", {"lint": "failure"}, "lint: expected 'success'"),
        ("push", "false", {"coverage": "cancelled"}, "coverage: expected 'success'"),
        # A skip the plan did not order is a failure, whatever the event.
        ("push", "false", UBUNTU, "test-ubuntu: expected 'success'"),
        ("push", "", UBUNTU, "test-ubuntu: expected 'success'"),
        ("push", "True", UBUNTU, "test-ubuntu: expected 'success'"),
        ("push", "false", {"coverage": "skipped"}, "coverage: expected 'success'"),
        (
            "pull_request",
            "true",
            UBUNTU,
            "test-ubuntu: expected 'success'",
        ),
        ("schedule", "true", UBUNTU, "test-ubuntu: expected 'success'"),
        ("workflow_dispatch", "true", UBUNTU, "test-ubuntu: expected 'success'"),
        # The ordered skip covers exactly the three Ubuntu jobs, and only as skips.
        ("push", "true", {**UBUNTU, "type": "skipped"}, "type: expected 'success'"),
        ("push", "true", {**UBUNTU, "lint": "failure"}, "lint: expected 'success'"),
        ("push", "true", {**UBUNTU, "plan": "failure"}, "plan: expected 'success'"),
        ("push", "true", {**UBUNTU, "test-ubuntu": "cancelled"}, "test-ubuntu: expected 'skipped'"),
        ("push", "true", {**UBUNTU, "test-ubuntu": "failure"}, "test-ubuntu: expected 'skipped'"),
        ("push", "true", {**UBUNTU, "coverage": "failure"}, "coverage: expected 'skipped'"),
        ("push", "true", {}, "test-ubuntu: expected 'skipped'"),
    ],
)
def test_fails(event: str, skip: str, overrides: dict[str, str], problem: str) -> None:
    done = _aggregate(event, skip, **overrides)
    assert done.returncode == 1, done.stdout + done.stderr
    assert problem in done.stdout


# --- nightly-watch -------------------------------------------------------------------------------

_NODE_HARNESS = """
const { script, jobs, issues } = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const calls = [];
const record = (name) => async (args) => { calls.push([name, args]); };
const github = {
  paginate: async (list) => list(),
  rest: {
    actions: { listJobsForWorkflowRun: () => jobs },
    issues: {
      listForRepo: () => issues,
      create: record('create'), createComment: record('createComment'), update: record('update'),
    },
  },
};
const context = {
  repo: { owner: 'o', repo: 'r' }, serverUrl: 'https://example.test', runId: 1, sha: 'abcdef0123',
};
const run = Object.getPrototypeOf(async () => {}).constructor('github', 'context', script);
run(github, context).then(() => console.log(JSON.stringify(calls)));
"""
_OPEN_ISSUE = {"number": 953, "body": "<!-- nightly-ci-watch -->\nolder"}
_RAN = [{"name": "set up"}]


def _watch(jobs: list[dict[str, Any]], issues: list[dict[str, Any]]) -> list[Any]:
    """Run the script ci.yml holds. The job itself is in the list it reads, still running."""
    [step] = _jobs()["nightly-watch"]["steps"]
    watch = {"name": "nightly-watch", "conclusion": None, "steps": []}
    done = subprocess.run(
        ["node", "-e", _NODE_HARNESS],
        input=json.dumps(
            {"script": step["with"]["script"], "jobs": [*jobs, watch], "issues": issues}
        ),
        capture_output=True, encoding="utf-8", check=False,
    )
    assert done.returncode == 0, done.stderr
    calls: list[Any] = json.loads(done.stdout)
    return calls


def _job(name: str, conclusion: str, steps: list[dict[str, str]]) -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "steps": steps}


def test_a_nightly_macos_never_ran_on_is_reported_and_told_apart_from_a_failure() -> None:
    [[call, args]] = _watch(
        [
            _job("lint", "success", _RAN),
            _job("test (3.11, macos-latest)", "cancelled", []),
            _job("test (3.12, macos-latest)", "failure", _RAN),
            _job("test (3.13, windows-latest)", "cancelled", _RAN),
        ],
        [],
    )
    assert call == "create"
    listed = [line for line in args["body"].splitlines() if line.startswith("- ")]
    assert listed == [
        "- `test (3.11, macos-latest)`: never started, not tested",
        "- `test (3.12, macos-latest)`: failure",
        "- `test (3.13, windows-latest)`: cancelled",
    ]


def test_an_open_nightly_issue_stays_open_while_macos_does_not_start() -> None:
    calls = _watch([_job("test (3.11, macos-latest)", "cancelled", [])], [_OPEN_ISSUE])
    assert [name for name, _ in calls] == ["createComment"]


def test_a_nightly_where_every_job_passed_closes_the_open_issue() -> None:
    calls = _watch([_job("test (3.11, macos-latest)", "success", _RAN)], [_OPEN_ISSUE])
    assert [name for name, _ in calls] == ["createComment", "update"]
    assert calls[1][1]["state"] == "closed" and calls[1][1]["issue_number"] == 953
