"""T400: fast rejections, a review list of possible unstated requirements.

The ledgers and audits are synthetic and built here; every expected row and count is read off
the fixture by hand. Each test that defends a rule names the mutation it was watched failing
against.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

from boardwatch.eligibility.audit import AuditRequirement, AuditSupport, AuditView
from boardwatch.reports import fast_rejections as fr
from boardwatch.reports.outcomes import Event, Record

NOW = datetime(2026, 12, 4, 18, 0)
SENT = NOW - timedelta(days=10)


def _record(
    rid: int,
    *,
    path: tuple[tuple[str, float], ...],
    source: str = "user",
    entry: str = "applied",
    undated: bool = False,
) -> Record:
    """Submitted at SENT; `path` is (status, hours after submission). Every event after the
    entry carries `source`."""
    events = [Event(entry, SENT, SENT, event_type="created", source="user")]
    for status, hours in path:
        at = SENT + timedelta(hours=hours)
        events.append(Event(status, at, at, from_status=events[-1].to_status, source=source))
    return Record(rid, events[-1].to_status or entry,
                  SENT if entry == "applied" else None, tuple(events), None,
                  undated_import=undated)


# --------------------------------------------------------------------------------- selection


def test_a_rejection_at_47_hours_is_listed_and_one_at_49_is_not() -> None:
    """Mutation watched failing: a 72-hour window (49 h listed)."""
    listed = fr.select_fast_rejections([
        _record(1, path=(("rejected", 47),)),
        _record(2, path=(("rejected", 49),)),
    ])
    assert [(r.application_id, round(h, 1)) for r, h in listed] == [(1, 47.0)]


def test_a_two_day_answer_across_a_dst_change_is_48_hours() -> None:
    """Group D follow-up 15. Submitted and rejected on day-dated entries, each that day's local
    noon in Chicago: Oct 31 2026 (CDT, 17:00 UTC) and Nov 2 (CST, 18:00 UTC). That is 49 h in UTC
    and 48 h on the wall clock, inside the window. Mutation watched failing: UTC elapsed time
    (not listed)."""
    import os
    import time

    if not hasattr(time, "tzset"):
        import pytest

        pytest.skip("time.tzset is POSIX-only")
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/Chicago"
    time.tzset()
    try:
        sent, answered = datetime(2026, 10, 31, 17, 0), datetime(2026, 11, 2, 18, 0)
        events = (Event("applied", sent, sent, event_type="created", source="user"),
                  Event("rejected", answered, answered, from_status="applied", source="user"))
        listed = fr.select_fast_rejections([Record(1, "rejected", sent, events, None)])
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()
    assert [(r.application_id, hours) for r, hours in listed] == [(1, 48.0)]


def test_a_rejection_undone_by_a_move_back_to_applied_is_not_listed() -> None:
    """Group D follow-up 3: a mis-clicked rejection 5 h after submitting, undone, is no answer.
    The store read builds each record from `cycle`, which drops the corrected rejection."""
    from boardwatch.reports.outcomes import cycle

    rec = _record(1, path=(("rejected", 5.0), ("applied", 5.5)))
    corrected = Record(1, "applied", SENT, cycle(rec.events), None)
    assert fr.select_fast_rejections([corrected]) == []
    assert [r.application_id for r, _h in fr.select_fast_rejections([rec])] == [1]


def test_an_imported_rejection_is_excluded() -> None:
    """A rejection event written by an import is not a dated answer. Mutation watched failing:
    the source check dropped."""
    assert fr.select_fast_rejections([_record(1, path=(("rejected", 5),), source="import")]) == []


def test_an_answer_without_a_submission_time_is_excluded() -> None:
    """An undated import, and an application recorded straight as rejected, have no start.
    Mutation watched failing: the timing check dropped (the undated import is listed at 5 h)."""
    assert fr.select_fast_rejections([
        _record(1, path=(("rejected", 5),), undated=True),
        _record(2, path=(), entry="rejected"),
    ]) == []


def test_only_a_rejection_that_is_the_first_answer_counts() -> None:
    """An interview at 20 h then a rejection at 40 h is a human answer first, not a knockout.
    Mutation watched failing: any rejection inside the window (the interviewed one is listed)."""
    listed = fr.select_fast_rejections([
        _record(1, path=(("interviewing", 20), ("rejected", 40))),
        _record(2, path=(("rejected", 30),)),
    ])
    assert [r.application_id for r, _h in listed] == [2]


# ---------------------------------------------------------------------------------- abstains


def _req(rule_id: str | None, disposition: str, rationale: str | None = None,
         field: str | None = None) -> AuditRequirement:
    support = () if field is None else (AuditSupport({"field": field}, "", "fact"),)
    return AuditRequirement(rule_id, f"text of {rule_id}", "required", disposition, rationale,
                            "a quoted span", support)


def _audit(*reqs: AuditRequirement, historical: bool = False) -> AuditView:
    return AuditView("uncertain", NOW, historical, True, reqs)


def test_only_abstaining_rules_are_read_never_unmet_or_met() -> None:
    """Mutation watched failing: counting `unmet` rows (an INELIGIBLE rule read as a possible
    unstated requirement)."""
    audit = _audit(
        _req("work_authorization:needs_sponsorship", "unknown",
             "missing_profile_field:work_authorization.needs_sponsorship"),
        _req("experience_years:min_years", "unmet", "needs 5, have 1"),
        _req("degree:bachelors", "met", None, "facts.degree"),
        _req(None, "unknown"),
    )
    assert fr.abstains(audit) == [{
        "rule_id": "work_authorization:needs_sponsorship",
        "family": "work_authorization",
        "requiredness": "required",
        "missing_fact": "work_authorization.needs_sponsorship",
        "reason": "missing_profile_field:work_authorization.needs_sponsorship",
    }]


def test_an_abstain_without_a_missing_field_names_no_fact() -> None:
    audit = _audit(_req("clearance:active", "unknown", "no_span_found"))
    assert fr.abstains(audit)[0]["missing_fact"] is None


def test_a_missing_degree_years_or_graduation_abstain_yields_its_missing_fact() -> None:
    """Acceptance C (T400): the degree/years/graduation resolvers now write the uniform
    `missing_profile_field:` rationale, so `abstains()` extracts the fact instead of
    reporting `missing_fact: None` for a requirement nobody could decide."""
    audit = _audit(
        _req("degree:bachelor_required", "unknown", "missing_profile_field:highest_degree"),
        _req("experience_years:total_years_minimum", "unknown",
             "missing_profile_field:total_years_experience"),
        _req("student_status:graduation_cohort_required", "unknown",
             "missing_profile_field:education_timing.graduation_yyyymm"),
    )
    got = fr.abstains(audit)
    assert [a["missing_fact"] for a in got] == [
        "highest_degree",
        "total_years_experience",
        "education_timing.graduation_yyyymm",
    ]


# --------------------------------------------------------------------------------- aggregate


def test_families_are_counted_once_per_rejection_over_those_with_an_evaluation() -> None:
    """Three fast rejections: two abstained on work authorization (one of them twice, and on
    clearance too), one had no stored evaluation. Work authorization 2 of 2, clearance 1 of 2.
    Mutations watched failing: counting rows rather than rejections (work authorization 3); the
    no-evaluation one in the denominator (2 of 3)."""
    wa = "missing_profile_field:work_authorization.needs_sponsorship"
    rows = [
        fr.FastRejection(1, 11, "SWE", "Acme", 30.0, "current", fr.abstains(_audit(
            _req("work_authorization:needs_sponsorship", "unknown", wa),
            _req("work_authorization:us_citizen", "unknown", wa),
            _req("clearance:active", "unknown", "no_span_found"),
        ))),
        fr.FastRejection(2, 12, "SRE", "Beta", 12.5, "historical", fr.abstains(_audit(
            _req("work_authorization:needs_sponsorship", "unknown", wa),
        ))),
        fr.FastRejection(3, None, None, None, 2.0, None, []),
    ]
    report = fr.fast_rejections_report(rows)
    assert report["window_hours"] == 48
    assert (report["listed"], report["with_evaluation"], report["without_evaluation"]) == (3, 2, 1)
    assert report["historical_evaluation"] == 1  # row 2; row 3 has no evaluation at all
    assert report["families"] == [
        {"family": "work_authorization", "rejections": 2},
        {"family": "clearance", "rejections": 1},
    ]
    assert report["wording"] == "possible unstated requirement"


# -------------------------------------------------------------------------------- the store


def _seed(tmp_path):  # type: ignore[no-untyped-def]
    """A closed posting with a stored evaluation (one abstain, one unmet), applied to and
    rejected at 30 h; an application with no posting, rejected at 5 h; one rejected at 60 h."""
    from sqlalchemy import insert

    from boardwatch.core.clock import utcnow
    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.eligibility import RequirementItem, record_evaluation
    from boardwatch.store.posting_blobs import insert_posting
    from boardwatch.store.tables import companies, jobs, posting_versions

    now = utcnow()
    sent = now - timedelta(days=10)
    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        cid = int(conn.execute(insert(companies).values(
            name="Acme", provider="greenhouse", slug="acme", source="user", watched=True,
        )).inserted_primary_key[0])

        def job() -> int:
            return int(conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0])

        posted_job = job()
        pid = int(insert_posting(
            conn, company_id=cid, job_id=posted_job, provider_posting_id="p1", title="SWE",
            normalized_title="swe", first_seen_at=sent, last_seen_at=sent, status="closed",
            consecutive_missing=0, content_hash="h1", body_text="body",
        ))
        vid = int(conn.execute(insert(posting_versions).values(
            posting_id=pid, content_hash="h1", body_text="body", captured_at=sent, run_id=None,
            capture_reason="new",
        )).inserted_primary_key[0])
        record_evaluation(
            conn, posting_version_id=vid, profile_hash="ph", profile_snapshot={},
            rules_hash="rh", rules_snapshot={}, input_fingerprint="fp1",
            engine_kind="deterministic", engine_version="v1", verdict="uncertain", score=None,
            requirements=[
                RequirementItem("required", "sponsorship", {"span": [0, 1]}, "unknown",
                                rule_id="work_authorization:needs_sponsorship",
                                rationale="missing_profile_field:work_authorization.needs_sponsorship"),
                RequirementItem("required", "years", {"span": [0, 1]}, "unmet",
                                rule_id="experience_years:min_years", rationale="needs 5"),
            ],
        )
        # An import: no recorded version, but its job has two postings; the lower id names it.
        imported_job = job()
        for ppid, title in (("p3", "Data Engineer"), ("p2", "Backend Engineer")):
            insert_posting(
                conn, company_id=cid, job_id=imported_job, provider_posting_id=ppid, title=title,
                normalized_title=title.lower(), first_seen_at=sent, last_seen_at=sent,
                status="closed", consecutive_missing=0, content_hash=ppid, body_text="body",
            )
        ids = []
        for job_id, version, hours in (
            (posted_job, vid, 30), (job(), None, 5), (job(), None, 60), (imported_job, None, 8),
        ):
            app = create_application(conn, job_id=job_id, posting_version_id=version,
                                     status="applied", source="user", occurred_at=sent)
            set_application_status(conn, application_id=app, to_status="rejected", source="user",
                                   occurred_at=sent + timedelta(hours=hours))
            ids.append(app)
    engine.dispose()
    return ids


def test_the_store_read_lists_each_fast_rejection_with_its_chains_abstains(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Through `record_evaluation` and `load_audit`, the production paths: the 30 h rejection
    carries its posting's one abstain (not the unmet rule), the 5 h one has no posting and so no
    evaluation, and the 60 h one is not listed."""
    from boardwatch.eligibility.catalog import load_rules
    from boardwatch.reports.outcomes import load_records
    from boardwatch.store.db import get_engine

    first, second, _late, imported = _seed(tmp_path)
    engine = get_engine(tmp_path / "data")
    with engine.connect() as conn:
        report = fr.load_fast_rejections(
            conn, load_records(conn), load_rules(tmp_path / "cfg"), None
        )
    engine.dispose()
    assert (report["listed"], report["with_evaluation"], report["without_evaluation"]) == (3, 1, 2)
    assert report["families"] == [{"family": "work_authorization", "rejections": 1}]
    rows = {r["application_id"]: r for r in report["rows"]}
    assert (rows[first]["company"], rows[first]["title"], rows[first]["evaluation"]) == (
        "Acme", "SWE", "historical",
    )
    assert rows[first]["hours_to_rejection"] == 30.0
    assert [a["rule_id"] for a in rows[first]["abstains"]] == [
        "work_authorization:needs_sponsorship"
    ]
    assert (rows[second]["posting_id"], rows[second]["evaluation"], rows[second]["abstains"]) == (
        None, None, [],
    )
    # The import is named by its job's lower-id posting (p3 was inserted first, so it has it) and
    # carries no evaluation: which version was sent is not known.
    assert (rows[imported]["company"], rows[imported]["title"], rows[imported]["evaluation"]) == (
        "Acme", "Data Engineer", None,
    )
    assert rows[imported]["posting_id"] is not None


def test_stats_outcomes_fast_rejections_prints_the_list_and_the_family_counts(
    tmp_path, monkeypatch  # type: ignore[no-untyped-def]
) -> None:
    """The flag prints the list and the family counts, as JSON with `--json`."""
    import json

    from typer.testing import CliRunner

    from boardwatch.cli.app import app

    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _seed(tmp_path)
    runner = CliRunner()
    got = runner.invoke(app, ["stats", "outcomes", "--fast-rejections", "--json"])
    assert got.exit_code == 0, got.output
    report = json.loads(got.output)
    assert (report["listed"], report["families"]) == (
        3, [{"family": "work_authorization", "rejections": 1}],
    )
    text = runner.invoke(app, ["stats", "outcomes", "--fast-rejections"])
    assert text.exit_code == 0, text.output
    said = " ".join(text.output.split())  # rich wraps at the terminal width
    assert "work_authorization abstained on 1 of 1" in said
    assert "possible unstated requirement, never a verdict" in said
    assert "Acme — Data Engineer" in said  # the import, named by its job's posting
    # The seeded evaluation is historical (no live identity matches it): the aggregate says so.
    assert "1 of the 1 evaluations below are historical" in said
    assert "missing fact work_authorization.needs_sponsorship" in said
    # Rich read `[current evaluation]` as markup and dropped it (group D checkpoint, item 9).
    assert re.search(r"needs_sponsorship \[(current|historical) evaluation\]", said), said


def test_stats_outcomes_fast_rejections_reports_a_malformed_rules_file_without_a_traceback(
    tmp_path, monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Group D follow-up 6: an override `rules.yaml` that is not YAML is named, exit 1."""
    from typer.testing import CliRunner  # noqa: PLC0415

    from boardwatch.cli.app import app  # noqa: PLC0415

    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _seed(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "rules.yaml").write_text("families: [unclosed\n")
    got = CliRunner().invoke(app, ["stats", "outcomes", "--fast-rejections"])
    assert got.exit_code == 1, got.output
    assert got.exception is None or isinstance(got.exception, SystemExit)
    said = " ".join(got.output.split())
    assert "rules:" in said and "invalid YAML" in said


@pytest.mark.parametrize("flags", [[], ["--fast-rejections"]])
def test_stats_outcomes_refuses_a_wal_unsafe_store_without_a_traceback(
    tmp_path, monkeypatch, flags,  # type: ignore[no-untyped-def]
) -> None:
    """Group D follow-up 2. The detector is patched as `test_readonly_engine.py` does: the unsafe
    configuration (a container writing a host bind-mount) cannot be made in a same-OS test."""
    from typer.testing import CliRunner  # noqa: PLC0415

    from boardwatch.cli.app import app  # noqa: PLC0415

    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    _seed(tmp_path)
    monkeypatch.setattr("boardwatch.store.db.unsafe_wal_filesystem", lambda _path: "virtiofs")
    got = CliRunner().invoke(app, ["stats", "outcomes", *flags])
    assert got.exit_code == 1, got.output
    assert got.exception is None or isinstance(got.exception, SystemExit)
    assert "virtiofs" in " ".join(got.output.split())

