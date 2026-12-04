"""T386: show what was sent, and say when the file on record has changed since.

`GET /api/applications/<id>/sent` compares the hash T385 recorded (`sent.pdf_sha256`) with two
files read now: the `_applied/` copy reconcile filed, and the canonical PDF `/api/pdf/<posting>`
serves. `GET /api/applications/<id>/sent/pdf` serves the copy only when its bytes hash equal to the
record, and never falls back to the canonical file.

Every state is reached through the real mark route on a real listener, so the record under test is
the one T385 writes. Expected hashes and bytes are this module's own constants, never a value read
back from the code under test.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select

from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext
from boardwatch.delivery.queue import APPLIED_DIR, sync_queue
from boardwatch.store.applications import create_application
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.tables import application_events, applications, posting_versions
from tests.conftest import write_bundled_role_taxonomy
from tests.unit.test_applied_snapshot import (
    RETAILORED_BYTES,
    SENT_BYTES,
    _mark,
    _pdf,
    _retailor,
    _sha,
)
from tests.unit.test_web_server import JD_ELIGIBLE, NOW, _deliver, call, serving

ALTERED_BYTES = b"%PDF-1.7 the sent copy, edited by hand afterwards"


# Defined here rather than imported: importing a fixture shadows it at every test signature, which
# ruff flags as a redefinition (F811). The same three as `test_applied_snapshot.py`.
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


def _applied_lead(ctx: ApiContext, engine: Engine, *, filed: bool = True) -> tuple[int, int]:
    """Deliver one lead with a PDF, sync its queue folder (unless `filed` is False), and mark it
    applied through the web route. Returns `(posting_id, application_id)`."""
    pdf = _pdf(ctx)
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(pdf))
    if filed:
        with engine.begin() as conn:
            sync_queue(conn, root=ctx.queue_root, owner_name=ctx.owner_name)
    with serving(ctx) as live:
        assert _mark(live, posting_id)["outcome"] == "created"
    with engine.connect() as conn:
        application_id = int(conn.execute(select(applications.c.id)).scalar_one())
    return posting_id, application_id


def _copy(ctx: ApiContext) -> Path:
    """The PDF inside the one `_applied/` folder, found by listing the disk, not through the
    record: the test must not share the code's way of locating it."""
    [pdf] = list((ctx.queue_root / APPLIED_DIR).glob("*/*.pdf"))
    return pdf


def _check(ctx: ApiContext, application_id: int) -> dict[str, Any]:
    with serving(ctx) as live:
        response = call(live, f"/api/applications/{application_id}/sent", bearer=live.token)
    assert response.status == 200
    body: dict[str, Any] = response.json()
    return body


def _sent_pdf(ctx: ApiContext, application_id: int) -> Any:
    with serving(ctx) as live:
        return call(live, f"/api/applications/{application_id}/sent/pdf", bearer=live.token)


# --------------------------------------------------------------------------- the four states


def test_a_matching_copy_is_served_and_nothing_is_flagged(ctx: ApiContext, engine: Engine) -> None:
    posting_id, application_id = _applied_lead(ctx, engine)
    # The control: the copy on disk really holds the bytes that were sent.
    assert _copy(ctx).read_bytes() == SENT_BYTES

    body = _check(ctx, application_id)
    assert body["sent"]["pdf_sha256"] == _sha(SENT_BYTES)
    assert body["copy"] == "match"
    assert body["current"] == "same"
    assert body["jd_changed"] is False
    assert body["posting_id"] == posting_id

    response = _sent_pdf(ctx, application_id)
    assert response.status == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.body == SENT_BYTES


def test_a_retailor_flags_the_current_file_and_still_serves_the_sent_copy(
    ctx: ApiContext, engine: Engine
) -> None:
    posting_id, application_id = _applied_lead(ctx, engine)
    _retailor(engine, _pdf(ctx))

    body = _check(ctx, application_id)
    assert body["current"] == "differs"
    assert body["copy"] == "match"

    assert _sent_pdf(ctx, application_id).body == SENT_BYTES
    # The other link: the current file is the re-tailor, through the existing route.
    with serving(ctx) as live:
        assert call(live, f"/api/pdf/{posting_id}", bearer=live.token).body == RETAILORED_BYTES


def test_a_missing_copy_is_said_and_never_replaced(ctx: ApiContext, engine: Engine) -> None:
    _posting, application_id = _applied_lead(ctx, engine)
    _copy(ctx).unlink()

    body = _check(ctx, application_id)
    assert body["copy"] == "missing"
    # The canonical file still holds the sent bytes, so a fallback would have served them.
    assert body["current"] == "same"

    response = _sent_pdf(ctx, application_id)
    assert response.status == 404
    assert SENT_BYTES not in response.body


def test_an_altered_copy_is_said_and_the_canonical_file_is_never_served_instead(
    ctx: ApiContext, engine: Engine
) -> None:
    """The mutation "fall back to the canonical file when the copy is altered" fails here: the
    canonical file still holds exactly the bytes that were sent, so a fallback answers 200."""
    _posting, application_id = _applied_lead(ctx, engine)
    _copy(ctx).write_bytes(ALTERED_BYTES)

    body = _check(ctx, application_id)
    assert body["copy"] == "altered"
    assert body["current"] == "same"

    response = _sent_pdf(ctx, application_id)
    assert response.status == 404
    assert SENT_BYTES not in response.body
    assert ALTERED_BYTES not in response.body


# ------------------------------------------------------------------------ what is not recorded


def test_an_application_with_no_record_reads_absent(ctx: ApiContext, engine: Engine) -> None:
    """An import (and any mark before T385) has no `sent`: absent, never "nothing was sent"."""
    with engine.begin() as conn:
        _posting, job_id = _deliver(conn, "one", pdf_uri=str(_pdf(ctx)))
        application_id = create_application(conn, job_id=job_id, status="applied")

    body = _check(ctx, application_id)
    assert body == {
        "sent": None,
        "posting_id": None,
        "copy": None,
        "current": None,
        "jd_changed": None,
    }
    assert _sent_pdf(ctx, application_id).status == 404


def test_a_mark_with_no_folder_records_nothing_to_compare_the_copy_with(
    ctx: ApiContext, engine: Engine
) -> None:
    _posting, application_id = _applied_lead(ctx, engine, filed=False)
    body = _check(ctx, application_id)
    assert body["sent"]["queue_folder"] is None
    assert body["copy"] == "not_filed"
    assert body["current"] == "same"
    assert _sent_pdf(ctx, application_id).status == 404


def test_a_mark_whose_pdf_could_not_be_read_compares_nothing(
    ctx: ApiContext, engine: Engine
) -> None:
    with engine.begin() as conn:
        posting_id, _job = _deliver(conn, "one", pdf_uri=str(ctx.out_root / "gone.pdf"))
    with serving(ctx) as live:
        _mark(live, posting_id)
    with engine.connect() as conn:
        application_id = int(conn.execute(select(applications.c.id)).scalar_one())

    body = _check(ctx, application_id)
    assert body["sent"]["pdf_sha256"] is None
    assert body["copy"] == "unverifiable"
    assert body["current"] == "unverifiable"


def test_a_404_for_an_application_that_does_not_exist(ctx: ApiContext, engine: Engine) -> None:
    with serving(ctx) as live:
        assert call(live, "/api/applications/999/sent", bearer=live.token).status == 404
        assert call(live, "/api/applications/999/sent/pdf", bearer=live.token).status == 404


def test_the_routes_are_read_only(ctx: ApiContext, engine: Engine) -> None:
    """`sent` is a GET. A POST must not reach the note handler, which shares the URL prefix."""
    _posting, application_id = _applied_lead(ctx, engine)
    with engine.connect() as conn:
        before = conn.execute(select(application_events)).all()
    with serving(ctx) as live:
        response = call(
            live,
            f"/api/applications/{application_id}/sent",
            method="POST",
            bearer=live.token,
            body={"note": "should not land"},
        )
    assert response.status >= 400
    with engine.connect() as conn:
        assert conn.execute(select(application_events)).all() == before


# --------------------------------------------------------------------------------- containment


def test_a_recorded_folder_outside_the_applied_tree_is_never_opened(
    ctx: ApiContext, engine: Engine
) -> None:
    """A record whose `queue_folder` climbs out of `_applied/` reads missing, even when the place
    it names holds this job's details and a PDF with exactly the sent bytes."""
    _posting, application_id = _applied_lead(ctx, engine)
    folder = _copy(ctx).parent
    outside = ctx.out_root / "planted"
    outside.mkdir()
    (outside / "details.json").write_text((folder / "details.json").read_text("utf-8"), "utf-8")
    pdf_name = json.loads((folder / "details.json").read_text("utf-8"))["pdf_filename"]
    (outside / pdf_name).write_bytes(SENT_BYTES)
    with engine.begin() as conn:
        [event] = conn.execute(
            select(application_events).where(application_events.c.to_status == "applied")
        ).all()
        crafted = dict(event.detail_json["sent"])
        crafted["queue_folder"] = f"{APPLIED_DIR}/../../out/planted"
        # Appended as a later move into applied, which is the event the check reads.
        conn.execute(
            insert(application_events).values(
                application_id=application_id,
                event_type="status_change",
                from_status="applied",
                to_status="applied",
                occurred_at=NOW,
                recorded_at=NOW,
                source="web",
                detail_json={"sent": crafted},
            )
        )

    assert _check(ctx, application_id)["copy"] == "missing"
    assert _sent_pdf(ctx, application_id).status == 404


def test_a_folder_that_now_belongs_to_another_job_is_not_the_copy(
    ctx: ApiContext, engine: Engine
) -> None:
    """T172 can give the recorded path to a different job later. Its PDF is not what was sent,
    even when its bytes happen to match."""
    _posting, application_id = _applied_lead(ctx, engine)
    details_file = _copy(ctx).parent / "details.json"
    details = json.loads(details_file.read_text("utf-8"))
    details["job_id"] = int(details["job_id"]) + 1000
    details_file.write_text(json.dumps(details), "utf-8")

    assert _check(ctx, application_id)["copy"] == "missing"
    assert _sent_pdf(ctx, application_id).status == 404


# ------------------------------------------------------------------------------- the JD version


def test_a_jd_revised_after_applying_is_flagged(ctx: ApiContext, engine: Engine) -> None:
    posting_id, application_id = _applied_lead(ctx, engine)
    with engine.begin() as conn:
        conn.execute(
            insert(posting_versions).values(
                posting_id=posting_id,
                content_hash="v-revised",
                body_text=JD_ELIGIBLE + "\nA requirement added later.",
                captured_at=NOW.replace(year=NOW.year + 1),
                capture_reason="revised",
            )
        )
    assert _check(ctx, application_id)["jd_changed"] is True


# ----------------------------------------------------------------------------- the applied row


def test_each_applied_row_carries_what_was_sent_or_null(ctx: ApiContext, engine: Engine) -> None:
    _posting, marked = _applied_lead(ctx, engine)
    with engine.begin() as conn:
        _other, job_id = _deliver(conn, "two")
        imported = create_application(conn, job_id=job_id, status="applied", source="import")
    with serving(ctx) as live:
        rows = {
            row["application_id"]: row
            for row in call(live, "/api/applied", bearer=live.token).json()["rows"]
        }
    with engine.connect() as conn:
        pinned = conn.execute(
            select(applications.c.posting_version_id).where(applications.c.id == marked)
        ).scalar_one()
    assert rows[marked]["sent"] == {
        "pdf_sha256": _sha(SENT_BYTES),
        "persona": None,
        "posting_version_id": pinned,
    }
    assert rows[imported]["sent"] is None
