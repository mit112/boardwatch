"""T287: a real pipeline run reports itself in `<data_dir>/run-status.json` from start to end."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from boardwatch.core.settings import load_settings
from boardwatch.pipeline import runner
from boardwatch.pipeline.run_status import run_status_path
from boardwatch.store.db import get_engine
from tests.pipeline.test_pipeline_run import _ready


def _run(tmp_path: Path, data_dir: Path) -> runner.PipelineSummary:
    settings = load_settings(data_dir=data_dir)
    return runner.run_pipeline(
        get_engine(data_dir), settings, console=Console(quiet=True),
        out_root=tmp_path / "apps", resume_path=settings.config_dir / "resume.yaml",
        skip_scan=True, queue_root=tmp_path / "queue",
    )


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    path = tmp_path / "data"
    _ready(path)
    return path


def test_a_run_reports_its_id_every_stage_and_its_end(tmp_path: Path, data_dir: Path) -> None:
    seen: list[dict[str, object]] = []
    original = runner._StageClock.mark

    def mark(self: runner._StageClock, name: str, **kwargs: object) -> None:
        original(self, name, **kwargs)  # type: ignore[arg-type]
        seen.append(json.loads(run_status_path(data_dir).read_text(encoding="utf-8")))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runner._StageClock, "mark", mark)
        summary = _run(tmp_path, data_dir)

    assert summary.fatal is None
    assert seen and all(doc["state"] == "running" for doc in seen)  # live while the stages ran
    names = [d.name for d in summary.stage_durations]
    for count, doc in enumerate(seen, start=1):  # each mark was written AT its mark, not later
        assert [s["name"] for s in doc["stages"]] == names[:count]  # type: ignore[union-attr]
    assert seen[0]["run_id"] == summary.run_id
    done = json.loads(run_status_path(data_dir).read_text(encoding="utf-8"))
    assert (done["state"], done["run_id"], done["pid"], done["active"]) == (
        "ok", summary.run_id, os.getpid(), []
    )
    # every stage the run timed, in its order: from the summary, not from the writer
    assert [s["name"] for s in done["stages"]] == [d.name for d in summary.stage_durations]


def test_a_fatal_run_ends_failed_with_its_reason(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        runner, "_run_pipeline_leased",
        lambda *a, **kw: runner.PipelineSummary(run_id=7, fatal="cohort incomplete"),
    )
    _run(tmp_path, data_dir)
    done = json.loads(run_status_path(data_dir).read_text(encoding="utf-8"))
    assert (done["state"], done["fatal"]) == ("failed", "cohort incomplete")
