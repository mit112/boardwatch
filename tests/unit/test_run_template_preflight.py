"""`run` refuses an unedited or missing résumé template before it scans or writes anything.

The renderer refuses the same template at tailor time, after the scan and ranking have run (about
20 s on a fresh install, hours on a large one). The check here is the renderer's own
`resolve_template`, so the two cannot disagree; what is pinned is WHEN: no store file exists after
the refusal, so no `runs` row and no scan.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pytest
from typer.testing import CliRunner

from boardwatch.cli.app import app


def _invoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> tuple[int, str]:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("COLUMNS", "10000")
    (tmp_path / "config").mkdir(exist_ok=True)
    got = CliRunner().invoke(
        app,
        ["--data-dir", str(tmp_path / "data"), "run", "--out", str(tmp_path / "out"),
         "--queue-root", str(tmp_path / "queue"), *args],
    )
    return got.exit_code, " ".join(got.output.split())


def _bundled_template() -> str:
    return files("boardwatch.tailor.render.templates").joinpath("resume_base.tex").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("template", [None, "bundled"], ids=["missing", "unedited"])
def test_run_refuses_the_template_before_touching_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str | None
) -> None:
    (tmp_path / "config").mkdir()
    if template == "bundled":
        (tmp_path / "config" / "resume_template.tex").write_text(_bundled_template())
    code, said = _invoke(tmp_path, monkeypatch)
    assert code == 2, said  # no run row, so not exit 1 (RUN_CONTRACT.md)
    assert "résumé template refused" in said
    assert "resume_template.tex" in said
    assert not (tmp_path / "data" / "boardwatch.db").exists()


def test_run_with_no_leads_to_render_is_not_refused_for_its_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--top 0` renders nothing, so a template it would never use is no reason to refuse."""
    _code, said = _invoke(tmp_path, monkeypatch, "--top", "0", "--no-scan")
    assert "résumé template refused" not in said
