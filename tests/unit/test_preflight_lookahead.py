"""Parallel evaluation must preserve posting order across window refills."""

from itertools import islice
from pathlib import Path

import pytest

from boardwatch.eligibility import preflight
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import Facts, Policy

# With these facts/policy: degree bar unmet -> ineligible, experience bar met ->
# eligible, no requirement detected -> uncertain. The 3-cycle against TASK_SIZE=2
# (coprime) decorrelates verdict position from task boundaries, so any task-level
# reordering changes the verdict sequence.
_DEGREE = "A Bachelor's degree is required."
_EXPERIENCE = "5 years of experience is required."
_PLAIN = "We build lovely software."
_CYCLE = (_DEGREE, _EXPERIENCE, _PLAIN)


class _StubFuture:
    """Computes its task on `result()`. Submission order is the only order a consumer
    can observe, so a completion-order consumer (`pop`/`as_completed`) yields the last
    task's verdicts first and fails the sequence assertion."""

    def __init__(self, fn, task):
        self._fn = fn
        self._task = task

    def result(self):
        return self._fn(self._task)


class _StubPool:
    def __init__(self) -> None:
        self.tasks: list = []

    def submit(self, fn, task):
        self.tasks.append(task)
        return _StubFuture(fn, task)


def test_evaluated_ahead_yields_every_result_in_pending_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = Facts(highest_degree="none", total_years_experience=5)
    policy = Policy(families={"degree": "blocker", "experience_years": "blocker"})
    catalog = load_rules(tmp_path / "no-override")
    monkeypatch.setattr(preflight, "_WORKER_INPUTS", (facts, policy, catalog))
    monkeypatch.setattr(preflight, "TASK_SIZE", 2)
    monkeypatch.setattr(preflight, "TASKS_AHEAD_PER_WORKER", 2)

    workers = 2
    pending = [(1000 + i, _CYCLE[i % len(_CYCLE)], frozenset()) for i in range(25)]
    expected = ["ineligible", "eligible", "uncertain"] * 8 + ["ineligible"]

    pool = _StubPool()
    evaluated = preflight._evaluated_ahead(pool, pending, workers)  # type: ignore[arg-type]
    head = list(islice(evaluated, 1))

    # Lookahead premise: one result consumed, the whole window (workers *
    # TASKS_AHEAD_PER_WORKER tasks) is already submitted, as the leading slices.
    window = workers * 2
    assert pool.tasks == [pending[start : start + 2] for start in range(0, window * 2, 2)]

    rest = list(evaluated)
    assert [result.verdict for result in head + rest] == expected
    # The refill submitted every remaining task exactly once, partitioning `pending`.
    assert [item for task in pool.tasks for item in task] == pending
