"""`boardwatch gaps` (T383): the read-only command over a real store.

The no-write tests checksum every table through a separate read-only connection before and
after the command, because "it opened the store read-only" is the command's own claim and the
store's bytes are the deliverable.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, text
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.store.db import ensure_schema, get_engine, schema_chain
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import artifacts, board_scans, companies, jobs, posting_versions, runs
from tests.conftest import write_bundled_role_taxonomy

RESUME = """\
header:
  - "Test Owner"
  - "owner@example.com"
education:
  - "BSc Computer Science — thesis written in Rust"
skill_groups:
  - label: "Languages"
    items: ["Python"]
entries:
  - entry_id: "one"
    heading: "Engineer — Example Co — 2021"
    bullets:
      - bullet_id: "one-1"
        text: "Shipped internal tooling used by the whole team"
"""


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    write_bundled_role_taxonomy(config)
    (config / "resume.yaml").write_text(RESUME, encoding="utf-8")
    return tmp_path / "data"


def _seed(engine: Engine) -> None:
    now = utcnow() - timedelta(hours=1)
    with engine.begin() as conn:
        for key, body in (("a", "We work in Python and Kubernetes."), ("b", "We work in Rust.")):
            company = int(conn.execute(insert(companies).values(
                name=f"Acme {key}", provider="greenhouse", slug=f"acme-{key}", source="user",
                watched=True,
            )).inserted_primary_key[0])
            run = int(conn.execute(
                insert(runs).values(started_at=now, boards_attempted=0)
            ).inserted_primary_key[0])
            conn.execute(insert(board_scans).values(
                run_id=run, company_id=company, started_at=now, finished_at=now,
                status="complete", postings_listed=1,
            ))
            job = int(conn.execute(insert(jobs).values(created_at=now)).inserted_primary_key[0])
            posting = int(insert_posting(
                conn, company_id=company, job_id=job, provider_posting_id=key,
                title="Software Engineer", normalized_title="software engineer",
                url=f"https://boards.test/{key}", locations_json=["Boston, MA"],
                remote_policy="remote", posted_at=now, first_seen_at=now, last_seen_at=now,
                status="open", consecutive_missing=0, content_hash=f"hash-{key}", body_text=body,
            ))
            version = int(conn.execute(insert(posting_versions).values(
                posting_id=posting, content_hash=f"v-{key}", body_text=body, captured_at=now,
                capture_reason="new",
            )).inserted_primary_key[0])
            conn.execute(insert(artifacts).values(
                posting_version_id=version, kind="resume_tailored", uri=f"/out/{key}.tex",
                generator="boardwatch.tailor", media_type="text/x-tex",
                meta_json={"pdf_uri": None}, created_at=now, run_id=run,
            ))


def _snapshot(data_dir: Path) -> dict[str, str]:
    """`alembic_version` plus a checksum of every table's rows, read through `mode=ro`."""
    conn = sqlite3.connect(f"file:{data_dir / 'boardwatch.db'}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )]
        out = {"alembic_version": str(conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall())}
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()  # noqa: S608
            out[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
        return out
    finally:
        conn.close()


def _cli(data_dir: Path, args: list[str]):  # noqa: ANN202
    return CliRunner().invoke(app, ["--data-dir", str(data_dir), "gaps", *args])


def test_the_command_reports_and_writes_nothing(data_dir: Path) -> None:
    engine = get_engine(data_dir)
    ensure_schema(engine)
    _seed(engine)
    engine.dispose()
    before = _snapshot(data_dir)

    result = _cli(data_dir, ["--json", "--min-share", "0"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert (payload["leads"], payload["measured"]) == (2, 2)
    buckets = {t["term"]: t["bucket"] for t in payload["terms"]}
    assert buckets == {"Kubernetes": "gap", "Rust": "mentioned"}

    text_run = _cli(data_dir, [])
    assert text_run.exit_code == 0, text_run.output
    assert "share of your delivered leads that ask for it" in text_run.stdout
    assert "Kubernetes" in text_run.stdout

    assert _snapshot(data_dir) == before


def test_min_share_hides_rarer_terms(data_dir: Path) -> None:
    engine = get_engine(data_dir)
    ensure_schema(engine)
    _seed(engine)
    engine.dispose()
    # Each term is in 1 of 2 leads, so a 0.6 floor hides both.
    payload = json.loads(_cli(data_dir, ["--json", "--min-share", "0.6"]).stdout)
    assert payload["terms"] == []
    payload = json.loads(_cli(data_dir, ["--json", "--min-share", "0.5"]).stdout)
    assert len(payload["terms"]) == 2


def test_a_store_on_an_older_revision_is_refused_and_not_migrated(data_dir: Path) -> None:
    """Mutation watched failing: opening through `get_engine` + `ensure_schema` (what every
    default-context command does) moves `alembic_version` to the head."""
    engine = get_engine(data_dir)
    ensure_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :v"),
                     {"v": schema_chain()[1]})
    engine.dispose()
    before = _snapshot(data_dir)

    result = _cli(data_dir, [])
    assert result.exit_code == 1
    assert "boardwatch init" in result.output or "migration" in result.output
    assert _snapshot(data_dir) == before


def test_an_absent_store_is_refused_and_not_created(data_dir: Path) -> None:
    result = _cli(data_dir, [])
    assert result.exit_code == 1
    assert not (data_dir / "boardwatch.db").exists()
