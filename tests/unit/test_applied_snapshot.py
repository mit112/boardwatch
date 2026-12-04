"""T385: the event that records a move into `applied` names what was sent.

The web mark path (`POST /api/queue/<id>/applied`) and `track add --status applied` both write a
`sent` object into that event's `detail_json`: the delivered tailored artifact `resolve_pdf` would
serve, the SHA-256 of the PDF's bytes read at mark time, and what boardwatch knew about the lead
then. A re-tailor afterwards makes a new artifact row and may overwrite the same PDF path, so the
ledger is the only place that still says which bytes went out.

Expected hashes are computed here from bytes this module wrote, never by calling the code under
test. The web tests go over TCP through `test_web_server.py`'s own server and seeding, so the lead
is shaped exactly like the ones its queue tests serve.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select, update
from typer.testing import CliRunner

from boardwatch.cli import track_cmd
from boardwatch.cli.app import app
from boardwatch.core.settings import load_settings
from boardwatch.delivery import api as api_mod
from boardwatch.delivery.api import ApiContext, application_events_payload, detail_payload
from boardwatch.store.applications import (
    SENT_KEYS,
    UnknownSentKeysError,
    create_application,
    mark_job_applied,
)
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.tables import (
    application_events,
    applications,
    artifacts,
    posting_versions,
    postings,
)
from boardwatch.tailor.load import scaffold_template
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_web_server import JD_ELIGIBLE, NOW, _deliver, _gate, call, serving

SENT_BYTES = b"%PDF-1.7 the resume that was actually sent"
RETAILORED_BYTES = b"%PDF-1.7 a later re-tailor of the same lead"

#: The spec's list (ticket T385, build step 2), written out by hand. Adding, renaming or dropping
#: a key in `SENT_KEYS` without updating this list fails `test_the_sent_keys_are_the_specs_closed_set`.
SPEC_KEYS = frozenset({
    "artifact_id", "artifact_content_hash", "pdf_sha256", "pdf_uri", "pdf_missing_reason",
    "persona", "bundle_identity", "posting_version_id", "queue_folder",
    "score", "why", "lane", "coverage_fraction", "judge_verdict", "provider", "first_seen",
    "posted_at", "verdict",
})


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    write_bundled_role_taxonomy(tmp_path / "config")


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    (tmp_path / "out").mkdir()
    (tmp_path / "queue").mkdir()
    return ApiContext(
        settings=load_settings(),
        out_root=(tmp_path / "out").resolve(),
        queue_root=(tmp_path / "queue").resolve(),
        owner_name="Example Owner",
        platform="darwin",
    )


def _pdf(ctx: ApiContext, data: bytes = SENT_BYTES) -> Path:
    path = ctx.out_root / "2026-08-26" / "acme" / "tailored.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _applied_events(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                select(application_events).where(application_events.c.to_status == "applied")
                .order_by(application_events.c.id)
            ).all()
        )


def _all_events(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        return list(conn.execute(select(application_events).order_by(application_events.c.id)))


def _only_artifact_id(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(artifacts.c.id)).scalar_one())


def _retailor(engine: Engine, pdf: Path) -> int:
    """What a re-tailor does (step 0): a NEW `artifacts` row, a later `created_at`, the SAME
    `pdf_uri` path, whose bytes it overwrites. Pass a different `pdf` for a re-tailor into
    another folder (a later day's run)."""
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with engine.begin() as conn:
        first = conn.execute(select(artifacts).order_by(artifacts.c.id).limit(1)).one()
        new_id = int(
            conn.execute(
                insert(artifacts).values(
                    posting_version_id=first.posting_version_id, kind=first.kind, uri=first.uri,
                    content_hash="retailored-tex", generator=first.generator,
                    media_type=first.media_type, meta_json={"pdf_uri": str(pdf)},
                    created_at=first.created_at + timedelta(hours=1), run_id=first.run_id,
                )
            ).inserted_primary_key[0]
        )
    pdf.write_bytes(RETAILORED_BYTES)
    return new_id


def _mark(live: Any, posting_id: int) -> dict[str, Any]:
    response = call(live, f"/api/queue/{posting_id}/applied", method="POST", bearer=live.token)
    assert response.status == 200
    body: dict[str, Any] = response.json()
    return body


# --------------------------------------------------------------------------------- the web path


def test_the_web_mark_records_the_bytes_it_would_serve(
    ctx: ApiContext, engine: Engine
) -> None:
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
        conn.execute(update(artifacts).values(content_hash="tex-hash-one"))
    artifact_id = _only_artifact_id(engine)

    with serving(ctx) as live:
        assert _mark(live, posting_id)["outcome"] == "created"

    [event] = _applied_events(engine)
    sent = event.detail_json["sent"]
    assert sent["pdf_sha256"] == _sha(SENT_BYTES)
    assert sent["pdf_missing_reason"] is None
    assert sent["pdf_uri"] == str(pdf)
    assert sent["artifact_id"] == artifact_id
    assert sent["artifact_content_hash"] == "tex-hash-one"
    # A4's version: the one `applications.posting_version_id` pins.
    with engine.connect() as conn:
        pinned = conn.execute(select(applications.c.posting_version_id)).scalar_one()
    assert sent["posting_version_id"] == pinned is not None
    # Spec values for this fixture, stated rather than recomputed: `_deliver`'s eligible JD under
    # the default profile, on a greenhouse board, posted three days before NOW.
    assert sent["verdict"] == "eligible"
    assert sent["provider"] == "greenhouse"
    assert sent["lane"] == "apply"
    assert sent["posted_at"] == (NOW - timedelta(days=3)).isoformat() + "+00:00"
    # An artifact written before the persona was recorded reads as unknown, never a guess.
    assert sent["persona"] is None
    assert sent["bundle_identity"] is None


def test_what_boardwatch_knew_is_the_panes_own_row(ctx: ApiContext, engine: Engine) -> None:
    """T398 reads these as "what boardwatch showed when you applied". They are the detail pane's
    row for this lead, read before the mark, not a second computation that could disagree."""
    # A master résumé, so coverage is measured, and a final-gate verdict, so neither field is the
    # `None` an implementation that never read them would also produce.
    resume = ctx.settings.config_dir / "resume.yaml"
    resume.parent.mkdir(parents=True, exist_ok=True)
    resume.write_text(scaffold_template(), encoding="utf-8")
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
        _gate(conn, posting_id, JD_ELIGIBLE, "eligible")
    with engine.connect() as conn:
        pane = detail_payload(conn, ctx, posting_id)
    assert pane is not None
    row = pane["row"]

    with serving(ctx) as live:
        _mark(live, posting_id)

    sent = _applied_events(engine)[0].detail_json["sent"]
    # The score is recomputed "as of now" and recency decays it between the two reads.
    assert row["score"] is not None
    assert sent["score"] == pytest.approx(row["score"], rel=1e-6)
    assert sent["why"] == row["why"] is not None
    # Spec values: the scaffold résumé covers this JD's one recognised term (test_web_server's
    # own measured case), and the gate said `eligible`.
    assert sent["coverage_fraction"] == row["coverage"] == 1.0
    assert sent["judge_verdict"] == row["judge_verdict"] == "eligible"
    assert sent["first_seen"] == row["first_seen"] is not None


def test_persona_and_bundle_identity_come_from_the_artifact_that_rendered_it(
    ctx: ApiContext, engine: Engine
) -> None:
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
        conn.execute(
            update(artifacts).values(
                meta_json={
                    "pdf_uri": str(pdf),
                    "persona_id": "backend",
                    "master_content_hash": "master-abc",
                    "projection_bundle_digest": "bundle-def",
                    "projection_projection_digest": "projection-123",
                }
            )
        )

    with serving(ctx) as live:
        _mark(live, posting_id)

    sent = _applied_events(engine)[0].detail_json["sent"]
    assert sent["persona"] == "backend"
    assert sent["bundle_identity"] == {
        "master_content_hash": "master-abc",
        "projection_bundle_digest": "bundle-def",
        "projection_digest": "projection-123",
    }


def test_a_retailor_after_marking_leaves_the_recorded_bytes_and_the_ledger_names_them(
    ctx: ApiContext, engine: Engine
) -> None:
    """The acceptance: mark, re-tailor, open the ledger. It names the bytes that were sent, and
    they differ from what the canonical PDF route now serves."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
    sent_artifact = _only_artifact_id(engine)

    with serving(ctx) as live:
        _mark(live, posting_id)
        new_artifact = _retailor(engine, pdf)
        with engine.connect() as conn:
            application_id = int(conn.execute(select(applications.c.id)).scalar_one())
        ledger = call(live, f"/api/applications/{application_id}/events", bearer=live.token)
        served = call(live, f"/api/pdf/{posting_id}", bearer=live.token)

    assert ledger.status == 200
    [created] = [e for e in ledger.json()["events"] if e["to_status"] == "applied"]
    assert created["sent"]["pdf_sha256"] == _sha(SENT_BYTES)
    assert created["sent"]["artifact_id"] == sent_artifact != new_artifact
    # The control: the canonical route really does serve the re-tailored bytes now, so "the
    # ledger still names the old ones" is a difference, not two reads of an unchanged file.
    assert served.status == 200
    assert served.body == RETAILORED_BYTES
    assert _sha(served.body) != created["sent"]["pdf_sha256"]


def test_a_repost_writes_no_event_and_does_not_rewrite_the_snapshot(
    ctx: ApiContext, engine: Engine
) -> None:
    """Mutation "always append" (record a fresh `sent` on every POST) fails both assertions: a
    second event appears, and it names the re-tailored bytes."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    with serving(ctx) as live:
        assert _mark(live, posting_id)["outcome"] == "created"
        before = _all_events(engine)
        assert len(before) == 1  # the control: the first mark did write
        _retailor(engine, pdf)
        assert _mark(live, posting_id)["outcome"] == "unchanged"

    after = _all_events(engine)
    assert [e.id for e in after] == [e.id for e in before]
    assert after[0].detail_json["sent"]["pdf_sha256"] == _sha(SENT_BYTES)


def test_a_mark_after_an_undo_records_the_bytes_sent_this_time(
    ctx: ApiContext, engine: Engine
) -> None:
    """A move back into applied after `withdrawn` is a new submission (T335), so it is a new
    record of what went out: the TRANSITIONED path writes `sent` as CREATED does."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    first_artifact = _only_artifact_id(engine)
    later_pdf = ctx.out_root / "2026-08-27" / "acme" / "tailored.pdf"

    with serving(ctx) as live:
        _mark(live, posting_id)
        undo = call(live, f"/api/queue/{posting_id}/unapplied", method="POST", bearer=live.token)
        assert undo.status == 200
        # A re-tailor into a later day's folder: a different path, so selecting the OLD artifact
        # would hash the old file and name the old row, and both assertions below would fail.
        second_artifact = _retailor(engine, later_pdf)
        assert _mark(live, posting_id)["outcome"] == "transitioned"

    first, second = _applied_events(engine)
    assert first.detail_json["sent"]["pdf_sha256"] == _sha(SENT_BYTES)
    assert first.detail_json["sent"]["artifact_id"] == first_artifact
    assert second.detail_json["sent"]["pdf_sha256"] == _sha(RETAILORED_BYTES)
    assert second.detail_json["sent"]["artifact_id"] == second_artifact != first_artifact
    assert second.detail_json["sent"]["pdf_uri"] == str(later_pdf)
    # The withdrawn move in between is not a submission and carries nothing.
    [withdrawn] = [e for e in _all_events(engine) if e.to_status == "withdrawn"]
    assert withdrawn.detail_json is None


@pytest.mark.parametrize(
    ("pdf_uri", "reason"),
    [("missing", "missing_file"), (None, "no_pdf"), ("outside", "outside_root")],
)
def test_a_pdf_that_cannot_be_read_still_marks_and_says_why(
    ctx: ApiContext, engine: Engine, tmp_path: Path, pdf_uri: str | None, reason: str
) -> None:
    outside = tmp_path / "elsewhere" / "tailored.pdf"
    outside.parent.mkdir()
    outside.write_bytes(SENT_BYTES)
    uri = {
        "missing": str(ctx.out_root / "gone" / "tailored.pdf"),
        "outside": str(outside),
        None: None,
    }[pdf_uri]
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=uri)

    with serving(ctx) as live:
        assert _mark(live, posting_id)["outcome"] == "created"

    sent = _applied_events(engine)[0].detail_json["sent"]
    assert sent["pdf_sha256"] is None
    assert sent["pdf_missing_reason"] == reason
    assert sent["pdf_uri"] == uri
    # The bytes were never read, but the artifact is still named.
    assert sent["artifact_id"] == _only_artifact_id(engine)


def test_the_queue_folder_is_the_applied_destination(ctx: ApiContext, engine: Engine) -> None:
    from boardwatch.delivery.queue import APPLIED_DIR, sync_queue

    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
    with engine.begin() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    [details] = list(ctx.queue_root.glob("*/details.json"))
    folder = details.parent

    with serving(ctx) as live:
        _mark(live, posting_id)

    sent = _applied_events(engine)[0].detail_json["sent"]
    assert sent["queue_folder"] == f"{APPLIED_DIR}/{folder.name}"
    # The control: the folder really did move there, so the recorded name is where it is.
    assert (ctx.queue_root / APPLIED_DIR / folder.name).is_dir()


@pytest.mark.parametrize(("change", "lane"), [("unjudged", "review"), ("closed", "closed")])
def test_the_lane_is_the_one_the_lead_was_in(
    ctx: ApiContext, engine: Engine, change: str, lane: str
) -> None:
    """An unevaluated lead routes to `_review` (A3), and a closed one to `_closed`; the pane still
    serves both, so both can be marked."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf), judge=change != "unjudged")
        if change == "closed":
            conn.execute(update(postings).values(status="closed", closed_at=NOW))
    with serving(ctx) as live:
        _mark(live, posting_id)
    assert _applied_events(engine)[0].detail_json["sent"]["lane"] == lane


def test_a_snapshot_that_fails_still_marks(
    ctx: ApiContext, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed taxonomy, an unreadable drain or a symlink loop raises inside the read. The
    owner's mark is the record that matters, so it is written, without a `sent`."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("unreadable drain")

    monkeypatch.setattr(api_mod, "lead_folder", broken)
    with serving(ctx) as live:
        assert _mark(live, posting_id)["outcome"] == "created"
    [event] = _applied_events(engine)
    assert event.detail_json is None


def test_an_occupied_applied_destination_records_no_folder(
    ctx: ApiContext, engine: Engine
) -> None:
    """T172: a different job's folder already holds `_applied/<name>`, so reconcile widens the
    name or refuses. The snapshot records None rather than the other job's folder."""
    from boardwatch.delivery.queue import APPLIED_DIR, sync_queue

    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
    with engine.begin() as conn:
        sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    [details] = list(ctx.queue_root.glob("*/details.json"))
    (ctx.queue_root / APPLIED_DIR / details.parent.name).mkdir(parents=True)

    with serving(ctx) as live:
        _mark(live, posting_id)
    assert _applied_events(engine)[0].detail_json["sent"]["queue_folder"] is None


def test_the_recorded_version_is_the_one_the_write_pins(engine: Engine) -> None:
    """The snapshot is read before the write transaction; a JD revision committed in between must
    not leave the event and the application naming different versions."""
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    stale: dict[str, Any] = dict.fromkeys(SPEC_KEYS)
    stale["posting_version_id"] = 999_999
    with engine.begin() as conn:
        mark_job_applied(conn, posting_id=posting_id, source="web", sent=stale)
    with engine.connect() as conn:
        pinned = conn.execute(select(applications.c.posting_version_id)).scalar_one()
        current = conn.execute(select(posting_versions.c.id)).scalar_one()
    assert pinned == current
    assert _applied_events(engine)[0].detail_json["sent"]["posting_version_id"] == current


# ------------------------------------------------------------------------- the store's contract


def test_the_sent_keys_are_the_specs_closed_set() -> None:
    assert SENT_KEYS == SPEC_KEYS


def test_the_snapshot_carries_exactly_the_closed_set(ctx: ApiContext, engine: Engine) -> None:
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
    with serving(ctx) as live:
        _mark(live, posting_id)
    assert set(_applied_events(engine)[0].detail_json["sent"]) == SPEC_KEYS


@pytest.mark.parametrize("change", ["extra", "missing"])
def test_a_sent_object_outside_the_closed_set_is_refused_and_nothing_is_written(
    ctx: ApiContext, engine: Engine, change: str
) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one")
    sent: dict[str, Any] = dict.fromkeys(SPEC_KEYS)
    if change == "extra":
        sent["resume_text"] = "not a key the ledger knows"
    else:
        del sent["pdf_sha256"]

    with pytest.raises(UnknownSentKeysError), engine.begin() as conn:
        mark_job_applied(conn, posting_id=posting_id, source="web", sent=sent)
    assert _all_events(engine) == []

    # The control: the same call with the closed set writes.
    with engine.begin() as conn:
        mark_job_applied(conn, posting_id=posting_id, source="web", sent=dict.fromkeys(SPEC_KEYS))
    assert len(_all_events(engine)) == 1


def test_an_application_written_without_a_snapshot_reads_as_absent(
    ctx: ApiContext, engine: Engine
) -> None:
    """`track import` writes through `create_application` and records no `sent`; neither does any
    application marked before T385. The ledger reader says `None`, not an empty object."""
    with engine.begin() as conn:
        _posting_id, job = _deliver(conn, "one")
        application_id = create_application(conn, job_id=job, status="applied", source="import")
    with engine.connect() as conn:
        payload = application_events_payload(conn, application_id)
    assert payload is not None
    [event] = payload["events"]
    assert event["sent"] is None


# ---------------------------------------------------------------------------------- `track add`


runner = CliRunner()


def test_track_add_applied_records_the_same_snapshot(
    ctx: ApiContext, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(track_cmd, "DEFAULT_OUT_ROOT", ctx.out_root)
    monkeypatch.setattr(track_cmd, "DEFAULT_QUEUE_ROOT", ctx.queue_root)
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    result = runner.invoke(
        app,
        ["--data-dir", str(tmp_path / "data"), "track", "add", str(posting_id),
         "--status", "applied"],
    )
    assert result.exit_code == 0, result.output

    [event] = _applied_events(engine)
    assert event.source == "user"
    assert event.detail_json["sent"]["pdf_sha256"] == _sha(SENT_BYTES)
    assert set(event.detail_json["sent"]) == SPEC_KEYS


def test_track_add_interested_records_nothing(
    ctx: ApiContext, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(track_cmd, "DEFAULT_OUT_ROOT", ctx.out_root)
    monkeypatch.setattr(track_cmd, "DEFAULT_QUEUE_ROOT", ctx.queue_root)
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))

    result = runner.invoke(
        app, ["--data-dir", str(tmp_path / "data"), "track", "add", str(posting_id)]
    )
    assert result.exit_code == 0, result.output
    [event] = _all_events(engine)
    assert event.to_status == "interested"
    assert event.detail_json is None
