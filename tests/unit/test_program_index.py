"""The program logs' spanning indexes must name every heading, and no other (D-108, D-789)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.program_index.__main__ import DOCS, main
from tools.program_index.index import SPECS, check_index

DECISIONS_SPEC, METRICS_SPEC = SPECS

DECISIONS_LIVE = """# DECISIONS

| # | File | Decision |
|---|---|---|
| D-001 | DECISIONS-ARCHIVE.md | An archived one |
| D-002 | DECISIONS.md | A live one |

---

## D-002 — A live one

Body.
"""

DECISIONS_ARCHIVE = """# ARCHIVE

## D-001 — An archived one
"""

# The index's own heading is above the index, so it owes no row of its own.
METRICS_LIVE = """# METRICS

## Index — spans both files

| File | Section |
|---|---|
| METRICS-ARCHIVE.md | Old thing |
| METRICS.md | Run log |

---

## Run log

rows
"""

METRICS_ARCHIVE = """# ARCHIVE

## Old thing
"""


def _seed(docs: Path) -> None:
    docs.mkdir(parents=True, exist_ok=True)
    # `encoding="utf-8"` on the fixtures too: they carry the same em-dash the real logs do, so
    # a locale-encoded write would make these tests fail for the tool's own reason on Windows.
    (docs / "DECISIONS.md").write_text(DECISIONS_LIVE, encoding="utf-8")
    (docs / "DECISIONS-ARCHIVE.md").write_text(DECISIONS_ARCHIVE, encoding="utf-8")
    (docs / "METRICS.md").write_text(METRICS_LIVE, encoding="utf-8")
    (docs / "METRICS-ARCHIVE.md").write_text(METRICS_ARCHIVE, encoding="utf-8")


def test_a_true_index_has_no_errors() -> None:
    assert check_index(DECISIONS_SPEC, DECISIONS_LIVE, DECISIONS_ARCHIVE) == ()


def test_the_index_heading_itself_owes_no_row_but_a_section_below_it_does() -> None:
    assert check_index(METRICS_SPEC, METRICS_LIVE, METRICS_ARCHIVE) == ()

    [error] = check_index(METRICS_SPEC, METRICS_LIVE + "\n## New\n", METRICS_ARCHIVE)
    assert "'New'" in error and "no index row" in error


def test_a_new_entry_changes_one_index_row_and_no_other() -> None:
    """D-789: a row holds nothing that an edit elsewhere in the file can move."""
    live = DECISIONS_LIVE.replace(
        "| D-002 | DECISIONS.md | A live one |\n",
        "| D-002 | DECISIONS.md | A live one |\n| D-003 | DECISIONS.md | New |\n",
    ) + "\n## D-003 — New\n"

    assert check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE) == ()


def test_a_heading_with_no_index_row_is_reported() -> None:
    live = DECISIONS_LIVE + "\n## D-003 — Never indexed\n"

    [error] = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert "D-003" in error and "no index row" in error


def test_an_archived_heading_with_no_index_row_is_reported() -> None:
    archive = DECISIONS_ARCHIVE + "\n## D-000 — Never indexed\n"

    [error] = check_index(DECISIONS_SPEC, DECISIONS_LIVE, archive)
    assert "D-000" in error and "no index row" in error


def test_a_row_naming_a_heading_that_does_not_exist_is_reported() -> None:
    live = DECISIONS_LIVE.replace(
        "| D-002 | DECISIONS.md | A live one |",
        "| D-002 | DECISIONS.md | A live one |\n| D-009 | DECISIONS.md | Ghost |",
    )

    [error] = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert "D-009" in error and "no heading" in error


def test_a_row_naming_the_wrong_file_is_reported() -> None:
    live = DECISIONS_LIVE.replace("| D-001 | DECISIONS-ARCHIVE.md |", "| D-001 | DECISIONS.md |")

    errors = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert any("'D-001' has no heading in DECISIONS.md" in error for error in errors)


def test_a_row_in_the_old_format_is_refused() -> None:
    """A branch from before D-789 still carries a line number in its row."""
    old = DECISIONS_LIVE.replace("| DECISIONS.md | A live", "| DECISIONS.md | 99 | A live")
    [error] = check_index(DECISIONS_SPEC, old, DECISIONS_ARCHIVE)
    assert "'D-002' holds a line number" in error

    old = METRICS_LIVE.replace("| METRICS.md | Run log", "| METRICS.md | 12 | Run log")
    [error] = check_index(METRICS_SPEC, old, METRICS_ARCHIVE)
    assert "'Run log' holds a line number" in error


def test_an_old_format_row_with_no_entry_is_not_skipped() -> None:
    live = DECISIONS_LIVE.replace(
        "| A live one |\n", "| A live one |\n| D-009 | DECISIONS.md | 12 | Ghost |\n"
    )

    errors = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert any("'D-009' has no heading" in error for error in errors)


def test_a_repeated_heading_is_reported() -> None:
    """Ambiguity must resolve to nothing, not to whichever copy came first."""
    live = DECISIONS_LIVE + "\n## D-002 — A live one, again\n"

    errors = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert any("duplicate heading 'D-002'" in error for error in errors)
    assert any("has no heading" in error for error in errors)


def test_a_row_quoted_inside_a_code_fence_is_prose_not_an_index_row() -> None:
    """These logs illustrate their own format, so a fence-blind scan would read the example."""
    live = DECISIONS_LIVE.replace(
        "| # | File | Decision |",
        "```\n| D-042 | DECISIONS-ARCHIVE.md | An example row |\n```\n\n| # | File | Decision |",
    )

    assert check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE) == ()


def test_a_heading_quoted_inside_a_code_fence_is_not_a_heading() -> None:
    """`METRICS.md` tells the reader to grep for '^## '; quoting that output must be safe."""
    live = METRICS_LIVE + "\n```\n## Run log\n```\n"

    assert check_index(METRICS_SPEC, live, METRICS_ARCHIVE) == ()


def test_a_stray_row_below_the_index_does_not_disable_the_missing_row_check() -> None:
    """The index is the first unbroken run of rows; anything later is prose."""
    live = DECISIONS_LIVE + "\n## D-003 — Never indexed\n\n| D-042 | DECISIONS.md | stray |\n"

    [error] = check_index(DECISIONS_SPEC, live, DECISIONS_ARCHIVE)
    assert "D-003" in error and "no index row" in error


def test_the_check_passes_a_true_index_and_fails_a_wrong_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_path)
    assert main(["--docs", str(tmp_path)]) == 0
    assert "DECISIONS.md: index is current" in capsys.readouterr().out

    broken = DECISIONS_LIVE + "\n## D-003 — Never indexed\n"
    (tmp_path / "DECISIONS.md").write_text(broken, encoding="utf-8")
    assert main(["--docs", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "DECISIONS.md: index is current" not in captured.out
    assert "METRICS.md: index is current" in captured.out
    assert "no index row" in captured.err


def test_an_unreadable_docs_directory_is_a_broken_check_not_a_clean_one(tmp_path: Path) -> None:
    assert main(["--docs", str(tmp_path / "absent")]) == 2


def test_the_real_program_indexes_are_current() -> None:
    """The gate: every heading in the repo has its index row, and every row its heading."""
    for spec in SPECS:
        errors = check_index(
            spec,
            (DOCS / spec.live).read_text(encoding="utf-8"),
            (DOCS / spec.archive).read_text(encoding="utf-8"),
        )
        assert errors == (), f"{spec.live}: {errors}"


def test_the_tool_never_relies_on_the_LOCALE_encoding() -> None:  # noqa: N802
    """Run the real entry point with `EncodingWarning` promoted to an error.

    This is the defect that took CI down on Windows and could not be caught on macOS: a
    `read_text()` with no encoding picks up the locale's, which is cp1252 on a Windows runner,
    and the decision headings are matched on `## D-113 — `. The em-dash decoded to mojibake and
    every one of 114 index rows was reported as having no heading — a corrupt-index message for
    a corrupt-decoder cause.

    Asserting through `-X warn_default_encoding` rather than by grepping the source: it catches
    any unencoded read or write the tool grows later, including inside a helper, and it runs the
    same on every platform. A test that only checked today's two call sites would go quiet the
    moment somebody added a third.
    """
    import subprocess  # noqa: PLC0415
    import sys  # noqa: PLC0415

    result = subprocess.run(
        [sys.executable, "-X", "warn_default_encoding", "-W", "error::EncodingWarning",
         "-m", "tools.program_index"],
        capture_output=True, text=True,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    assert "EncodingWarning" not in result.stderr, result.stderr
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
