"""T340 slice 1: a continued scan (T353) counts a settled `head` board as `head`, not as failed."""

from pathlib import Path
from types import SimpleNamespace

from boardwatch.scan.coordinator import ScanSummary, _carry_settled
from boardwatch.scan.resume import ResumePoint, SettledBoard
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.queries import insert_run


def test_a_settled_head_board_is_counted_head(tmp_path: Path) -> None:
    engine = get_engine(tmp_path)
    ensure_schema(engine)
    run_id = insert_run(engine)
    settled = (
        SettledBoard(company_id=1, status="head", postings_listed=4, error=None, dead=False,
                     empty_guarded=False),
        SettledBoard(company_id=2, status="partial", postings_listed=2, error=None, dead=False,
                     empty_guarded=False),
    )
    rows = [SimpleNamespace(id=1, slug="front", provider="workday"),
            SimpleNamespace(id=2, slug="half", provider="workday")]
    summary = ScanSummary()
    _carry_settled(engine, summary, rows, ResumePoint(run_id, settled), True, {})
    assert (summary.head, summary.partial, summary.failed, summary.companies) == (1, 1, 0, 2)
    assert summary.errors == []  # a head board is not a failure with a missing reason
