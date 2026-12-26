"""Schema v1: 9 SQLAlchemy Core tables with named constraints (D18, D20).

Every table has an integer PK (except posting_events which uses autoincrement for
monotonic id space per D18, and app_state/http_cache which use text PKs).  All
CHECK constraints are named for stable Alembic autogenerate diffs.
"""

from __future__ import annotations

import json
import zlib
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from boardwatch.core.identity_kinds import IDENTITY_KIND_NAMES
from boardwatch.core.ledger import DISPOSITIONS, PERMANENT_DISPOSITIONS, REASON_NAMES

# Convention: naming convention is set at the MetaData level so Alembic
# autogenerate produces stable, predictable constraint names.
metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)

companies = Table(
    "companies",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("slug", Text, nullable=False),
    Column("tags_json", JSON, nullable=True),
    Column("source", Text, nullable=False),
    Column("watched", Boolean, nullable=False, default=False),
    Column("last_health", Text, nullable=True),
    Column("last_ok_at", DateTime, nullable=True),
    # When a person took this board off (`companies remove`); NULL again once a person watches it.
    # `watched = 0` alone also means "nobody ever watched it", which a lane may change (T524).
    Column("removed_at", DateTime, nullable=True),
    UniqueConstraint("provider", "slug"),
    # 'lane' is a company an aggregator lane discovered: neither shipped in the registry nor
    # typed by the user (D-285). Lane rows are inserted unwatched, so they never enter the
    # scan corpus or the coverage corpus.
    CheckConstraint("source IN ('registry', 'user', 'lane')", name="source_enum"),
    CheckConstraint(
        "last_health IN ('ok', 'empty', 'dead', 'error', 'unreachable')", name="last_health_enum"
    ),
)

postings = Table(
    "postings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("company_id", Integer, ForeignKey("companies.id"), nullable=False),
    Column("provider_posting_id", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("normalized_title", Text, nullable=False),
    Column("url", Text, nullable=True),
    Column("locations_json", JSON, nullable=True),
    Column("remote_policy", Text, nullable=False, default="unknown"),
    Column("department", Text, nullable=True),
    Column("posted_at", DateTime, nullable=True),
    Column("updated_at", DateTime, nullable=True),
    Column("first_seen_at", DateTime, nullable=False),
    Column("last_seen_at", DateTime, nullable=False),
    Column("status", Text, nullable=False, default="open"),
    Column("closed_at", DateTime, nullable=True),
    Column("consecutive_missing", Integer, nullable=False, default=0),
    # D-325. Consecutive `refetch_gone` liveness probes against this posting's OWN url, for the
    # postings whose company is `watched = 0` and which the board scanner therefore cannot
    # produce any absence signal for (D-314). Kept apart from `consecutive_missing` on purpose:
    # that column counts complete-board absences, and one counter fed by two different signals
    # could close a posting on one absence plus one 404 with no report able to say which.
    Column("death_strikes", Integer, nullable=False, default=0),
    # When the death probe last asked. NULL = never asked, which sorts first in the
    # least-recently-probed order so the sweep works the corpus front to back.
    Column("last_death_probe_at", DateTime, nullable=True),
    Column("content_hash", Text, nullable=False),
    Column("salary_min", Numeric, nullable=True),
    Column("salary_max", Numeric, nullable=True),
    Column("salary_currency", Text, nullable=True),
    Column("salary_period", Text, nullable=True),
    # Canonical-job annotation link (D28). Real FK; NOT-NULL enforced by trigger
    # (SQLite ALTER cannot add a NOT NULL column without a rebuild).
    Column("job_id", Integer, ForeignKey("jobs.id"), nullable=True),
    # T364. The body and the provider payload live in `posting_blobs`, so a row here is a few
    # hundred bytes and a page holds about nine: the corpus-wide reads walk 1 GB, not 25 GB. Three
    # facts the corpus reads need from those blobs are kept here instead, written with them by
    # `store.posting_blobs` and nowhere else.
    # `len(body_text.strip(BODY_STRIP_CHARS))`: `queries.body_is_empty` reads `= 0` from the index.
    Column("body_trimmed_len", Integer, nullable=False),
    # `raw_json`'s `$.employmentType` and `$.jobapps.employer_url`, as `json_extract` read them.
    Column("employment_type", Text, nullable=True),
    Column("jobapps_employer_url", Text, nullable=True),
    UniqueConstraint("company_id", "provider_posting_id"),
    Index("ix_postings_status_posted_at", "status", "posted_at"),
    Index("ix_postings_content_hash", "content_hash"),
    Index("ix_postings_job_id", "job_id"),
    # Answers the corpus-wide reads from the index alone. Named in `INDEXED BY` clauses, so the name
    # is load-bearing.
    Index(
        "ix_postings_corpus", "status", "company_id", "provider_posting_id", "body_trimmed_len",
        "content_hash",
    ),
    Index("ix_postings_id_status", "id", "status"),
    CheckConstraint(
        "remote_policy IN ('remote', 'hybrid', 'onsite', 'unknown')", name="remote_policy_enum"
    ),
    CheckConstraint("status IN ('open', 'closed')", name="status_enum"),
)

class ZlibText(TypeDecorator[str]):
    """Text stored as `zlib.compress(utf-8, 6)`; a reader gets the `str` back (T364)."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> bytes | None:
        return None if value is None else zlib.compress(value.encode("utf-8"), BLOB_LEVEL)

    def process_result_value(self, value: bytes | None, dialect: Dialect) -> str | None:
        return None if value is None else zlib.decompress(value).decode("utf-8")


class ZlibJSON(TypeDecorator[Any]):
    """A JSON value stored as its JSON text, zlib-compressed (T364).

    Python `None` is stored as SQL NULL. The migration compresses the text the old `JSON` column
    held, byte for byte, so a value decodes to what `JSON` returned before.
    """

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        if value is None:
            return None
        return zlib.compress(json.dumps(value).encode("utf-8"), BLOB_LEVEL)

    def process_result_value(self, value: bytes | None, dialect: Dialect) -> Any:
        return None if value is None else json.loads(zlib.decompress(value))


#: zlib level for both blob columns. 6 is zlib's default; the T364 proof measured 2.74x with it.
BLOB_LEVEL = 6

# T364. One row per posting, written in the transaction that writes the posting, by
# `store.posting_blobs` only. `body` is the posting's current body (the bytes of its current
# `posting_versions` row), `raw` the provider payload of its last sighting.
posting_blobs = Table(
    "posting_blobs",
    metadata,
    Column("posting_id", Integer, ForeignKey("postings.id"), primary_key=True),
    Column("body", ZlibText, nullable=False),
    Column("raw", ZlibJSON, nullable=True),
)

application_destinations = Table(
    "application_destinations",
    metadata,
    Column("posting_id", Integer, ForeignKey("postings.id"), primary_key=True),
    Column("url", Text, nullable=False),
    Column("source_url", Text, nullable=False),
    Column("evidence_ref", Text, nullable=False),
    Column("verified_at", DateTime, nullable=False),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("created_at", DateTime, nullable=False),
)

job_grouping_events = Table(
    "job_grouping_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    Column("from_job_id", Integer, ForeignKey("jobs.id"), nullable=True),
    Column("to_job_id", Integer, ForeignKey("jobs.id"), nullable=False),
    Column("method", Text, nullable=False),
    Column("algorithm_version", Text, nullable=True),
    Column("evidence_json", JSON, nullable=True),
    Column("created_at", DateTime, nullable=False),
    Index("ix_job_grouping_events_posting_id", "posting_id", "id"),
    sqlite_autoincrement=True,
)

posting_versions = Table(
    "posting_versions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("body_text", Text, nullable=False),
    Column("captured_at", DateTime, nullable=False),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    Column("capture_reason", Text, nullable=False),
    Index("ix_posting_versions_posting_captured", "posting_id", "captured_at", "id"),
    CheckConstraint(
        "capture_reason IN ('new', 'revised', 'backfill_original', 'backfill_from_revised_event')",
        name="capture_reason_enum",
    ),
)

posting_version_sources = Table(
    "posting_version_sources",
    metadata,
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), primary_key=True),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    Column("source_url", Text, nullable=False),
    Column("source_record_id", Text, nullable=False),
    Column("observed_at", DateTime, nullable=False),
    Column("payload_hash", Text, nullable=True),
)

posting_form_questions = Table(
    "posting_form_questions",
    metadata,
    # Keyed on the VERSION, not the posting: a revised requisition is a new subject and its
    # application form may have changed with it, which is exactly when the question is worth
    # re-asking. One row per version means one GET per lead for the life of that version.
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), primary_key=True),
    # The FETCHED form, not the match: `delivery/form_questions`' catalog is applied fresh on
    # every read, so adding a surface takes effect on the next reconcile without re-asking any
    # board. `questions[]` only — never the `compliance[]` EEO blocks, which are the same
    # boilerplate on every Greenhouse board.
    Column("questions_json", JSON, nullable=False),
    # When the board answered. Nothing expires a row today — a version is immutable, so its form
    # is asked about once — and this is what a later re-ask policy would be priced against.
    Column("fetched_at", DateTime, nullable=False),
)

board_scans = Table(
    "board_scans",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=False),
    Column("company_id", Integer, ForeignKey("companies.id"), nullable=False),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime, nullable=False),
    Column("status", Text, nullable=False),
    Column("postings_listed", Integer, nullable=False, default=0),
    Column("error", Text, nullable=True),
    Column("dead", Boolean, nullable=False, server_default="0"),
    Column("pipeline_scan", Boolean, nullable=False, server_default="0"),
    # T334 (D-705): this scan was refused as evidence of closure by the empty-complete guard
    # (`scan/apply._empty_complete_is_evidence_of_nothing`), written at the guard's own site and
    # never inferred from `postings_listed = 0`, which matches 1,224 boards against the 73 the
    # guard actually fired on (a multi-request provider writes 0 whenever every id is known).
    # NULL means "written before this column existed": not evidence either way, and it breaks
    # a guarded streak exactly as a False does. Every row written since carries a real bool.
    Column("empty_guarded", Boolean, nullable=True),
    # Coverage instrument (D-271). Nullable: NULL means the board stated no total, which is
    # not the same claim as zero.
    Column("board_reported_total", Integer, nullable=True),
    Column("board_enumerated", Integer, nullable=True),
    Column("detail_deferred", Integer, nullable=True),
    Column("listing_gated", Integer, nullable=True),
    Column("board_total_censored", Integer, nullable=True),
    # T340's shadow (`BoardSnapshot.listing_pages`/`head_pages`/`head_missed`). NULL means the
    # provider does not compute it, or the row predates the column.
    Column("listing_pages", Integer, nullable=True),
    Column("head_pages", Integer, nullable=True),
    Column("head_missed", Integer, nullable=True),
    Column("listing_runs", Integer, nullable=True),  # `BoardSnapshot.listing_runs` (D-710)
    # T343: `BoardSnapshot.fetch_requests`/`request_seconds`/`detail_fetches`. NULL means the board
    # was not timed through the worker seam (a lane's row, a cap-failed board whose thread never
    # ended), or the row predates the columns.
    Column("fetch_requests", Integer, nullable=True),
    Column("request_seconds", Float, nullable=True),
    Column("detail_fetches", Integer, nullable=True),
    # T348: the `releasedAfter` bound a SmartRecruiters window listing was filtered on, whatever the
    # row's status. NULL means the listing was not filtered (every row before the column). Such a
    # row's totals are left NULL at the source: the window's `totalFound` is not the board's.
    Column("released_after", DateTime, nullable=True),
    # T340: a head scan listed only the board's newest pages (Workday), whatever the row's status.
    # Like a window it states no board totals and is never a full listing; unlike one it has no
    # bound, so it is flagged here and never in `released_after`. False on every earlier row.
    Column("head_scan", Boolean, nullable=False, server_default="0"),
    # Which subsystem wrote this row (D-285). A lane touching an already-watched board writes a
    # SECOND row for the same (company_id, run_id); coverage joins one BoardCoverage per row, so
    # without this the company is counted twice. Defaulted 'board': every pre-existing row is one.
    Column("scan_kind", Text, nullable=False, server_default="board"),
    # The lane that wrote a `scan_kind='lane'` row (T199), so a lane's captures are attributed by
    # the row rather than by admission alone. NULL on every board row and every pre-migration
    # lane row.
    Column("lane", Text, nullable=True),
    CheckConstraint(
        "status IN ('complete', 'partial', 'failed', 'unchanged', 'head')", name="status_enum"
    ),
    CheckConstraint("scan_kind IN ('board', 'lane')", name="scan_kind_enum"),
    # Answers "which companies have ever completed a scan" (`delivery_queries._board_ever_complete`)
    # from the index alone. Without it that read walks every row of the table and sorts them, and
    # the queue refresh issues it once per lead (D-686).
    Index("ix_board_scans_status_company", "status", "company_id"),
)

posting_events = Table(
    "posting_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=False),
    Column("created_at", DateTime, nullable=False),
    CheckConstraint("kind IN ('new', 'reopened', 'closed', 'revised')", name="kind_enum"),
    sqlite_autoincrement=True,  # D18: the monotonic cursor space — ids are never reused
)

extractions = Table(
    "extractions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("engine_version", Text, nullable=False),
    Column("json", JSON, nullable=False),
    Column("created_at", DateTime, nullable=False),
    UniqueConstraint("posting_id", "content_hash", "kind", "engine_version"),
    CheckConstraint("kind IN ('taxonomy')", name="kind_enum"),
)

profile = Table(
    "profile",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("text", Text, nullable=False),
    Column("skills_json", JSON, nullable=True),
    Column("taxonomy_version", Text, nullable=True),
    Column("target_titles_json", JSON, nullable=True),
    Column("exclude_titles_json", JSON, nullable=True),
    Column("locations_json", JSON, nullable=True),
    Column("remote_only", Boolean, nullable=False, default=False),
    Column("resume_max_pages", Integer, nullable=False, server_default="1"),
    # D-246. NOT NULL with a server default: `None` and "any" would otherwise be two hash
    # inputs for one behaviour, and `hashing.canonical` keeps an explicit null distinct from
    # a missing key. Closed vocabulary enforced in Python at the write site (ProfileInput),
    # not by a CHECK — retrofitting one to SQLite costs a full table rebuild.
    Column("target_seniority_band", Text, nullable=False, server_default="any"),
    # DESIGN-T183 B1. ISO-3166 alpha-3, uppercase; `[]` is undeclared. NOT NULL for the same
    # one-representation reason as the band; the vocabulary is enforced at ProfileInput.
    Column("target_countries_json", JSON, nullable=False, server_default="[]"),
    Column("eligibility_facts_json", JSON, nullable=True),
    Column("eligibility_policy_json", JSON, nullable=True),
    Column("updated_at", DateTime, nullable=False),
    CheckConstraint("id = 1", name="singleton"),
)

runs = Table(
    "runs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime, nullable=True),
    # D-670: scoped scans and fresh delivery do not belong in nightly history windows.
    Column("incremental", Boolean, nullable=False, server_default="0"),
    Column("boards_attempted", Integer, nullable=False, default=0),
    Column("boards_complete", Integer, nullable=True),
    # The rest of ScanSummary's four-way split (D-341). Nullable and NOT defaulted to 0: NULL
    # means a run predating this column, or one whose scan never ran, which absent≠zero keeps
    # distinct from a scan that genuinely found zero partial/unchanged/failed boards.
    Column("boards_partial", Integer, nullable=True),
    Column("boards_unchanged", Integer, nullable=True),
    Column("boards_head", Integer, nullable=True),  # T340's fifth member; NULL before the column
    Column("boards_failed", Integer, nullable=True),
    # The standing eligible corpus this run measured, lifted out of the funnel artifact so a
    # cross-run query can reach it (D-371). `corpus_candidates` is eligible + uncertain — the
    # deliverable verdicts — folded here because this is a rate numerator for the
    # corpus-regression detector, not a report; the funnel keeps the verdict split unfolded.
    # Nullable and NOT defaulted to 0, for the same reason as the board split above and with
    # sharper teeth: a defaulted 0 would make every pre-instrumentation run read as a
    # MEASURED empty corpus, which is the exact alarm state the detector watches for.
    Column("corpus_open", Integer, nullable=True),
    Column("corpus_evaluated", Integer, nullable=True),
    Column("corpus_candidates", Integer, nullable=True),
    Column("postings_seen", Integer, nullable=True),
    Column("new_count", Integer, nullable=True),
    Column("closed_count", Integer, nullable=True),
    Column("reopened_count", Integer, nullable=True),
    Column("errors_json", JSON, nullable=True),
    # Closed catalog: running | ok | failed. Enforced in Python at the write site
    # (RunStatus), not by a CHECK constraint, because adding one to an existing SQLite
    # table costs a full rebuild and this column has no backfill to protect.
    Column("status", Text, nullable=False, server_default="running"),
)

eligibility_inputs = Table(
    "eligibility_inputs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), nullable=False),
    Column("profile_hash", Text, nullable=False),
    Column("rules_hash", Text, nullable=False),
    Column("input_fingerprint", Text, nullable=False),
    Column("created_at", DateTime, nullable=False),
    UniqueConstraint("input_fingerprint"),
    # Serves the correlated `evaluated` anti-join in eligibility/preflight.py, which every
    # `boardwatch top` runs before it prints anything. Without it the only usable index is
    # `uq_eligibility_deterministic` on the OTHER table, so SQLite re-scans that index and
    # rowid-probes into this one once PER open posting. Measured on a copy of a live
    # 24,073-posting store: 141.54 s, against 0.14 s with this index. Column order matches
    # the subquery's predicates — correlated equality on posting_version_id first, then the
    # two identity hashes.
    Index("ix_eligibility_inputs_version_identity",
          "posting_version_id", "profile_hash", "rules_hash"),
)

# Each profile and each rules snapshot, once. `eligibility_inputs` keeps only the two hashes: a
# store of 6.2M inputs held 3 distinct profile snapshots and 14 distinct rules snapshots, each
# copied onto every row (5.3 GB, T363). A reader takes the snapshot by joining on (kind, hash).
# There is no foreign key: an input names a snapshot through one of two columns, and a foreign key
# cannot choose its table by `kind`. `record_evaluation` writes the snapshot before the input that
# names it. Append-only, like the table that refers to it.
eligibility_snapshots = Table(
    "eligibility_snapshots",
    metadata,
    Column("kind", Text, nullable=False),
    Column("hash", Text, nullable=False),
    Column("snapshot_json", JSON, nullable=False),
    PrimaryKeyConstraint("kind", "hash"),
    CheckConstraint("kind IN ('profile', 'rules')", name="kind_enum"),
)

eligibility_evaluations = Table(
    "eligibility_evaluations",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("input_id", Integer, ForeignKey("eligibility_inputs.id"), nullable=False),
    Column("engine_kind", Text, nullable=False),
    Column("engine_version", Text, nullable=False),
    Column("provider", Text, nullable=True),
    Column("model", Text, nullable=True),
    Column("prompt_version", Text, nullable=True),
    Column("idempotency_key", Text, nullable=True),
    Column("verdict", Text, nullable=False),
    Column("score", Numeric, nullable=True),
    Column("raw_output_json", JSON, nullable=True),
    Column("created_at", DateTime, nullable=False),
    # NULL = written before run attribution existed; never 0, never "run produced nothing".
    # Append-only table, so this is set at INSERT and can never be backfilled.
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    UniqueConstraint("idempotency_key"),
    Index("ix_eligibility_evaluations_input_created", "input_id", "created_at", "id"),
    # Deterministic idempotency (D30): partial unique index, declared here ONLY so the
    # schema-drift check (test_migrations_match_metadata) sees parity with the migration,
    # which is the sole DDL-executing source (op.execute, not Alembic autogenerate/create_all
    # — see p0_eligibility.py). UniqueConstraint cannot express a partial predicate; Index can.
    Index("uq_eligibility_deterministic", "input_id", "engine_version", unique=True,
          sqlite_where=text("engine_kind = 'deterministic'")),
    # The final gate's rows, a few thousandths of the table, which the reads keyed on the judge's
    # inputs probe per input (`eligibility.read._latest_gate_rows`). Created by
    # `perf_eligibility_evaluations_llm`, declared here for the schema-drift check.
    Index("ix_eligibility_evaluations_llm", "input_id", "id",
          sqlite_where=text("engine_kind = 'llm'")),
    CheckConstraint("engine_kind IN ('deterministic', 'llm')", name="engine_kind_enum"),
    CheckConstraint("verdict IN ('eligible', 'ineligible', 'uncertain')", name="verdict_enum"),
    CheckConstraint("score IS NULL OR (score >= 0 AND score <= 1)", name="score_range"),
)

eligibility_requirements = Table(
    "eligibility_requirements",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("evaluation_id", Integer, ForeignKey("eligibility_evaluations.id"), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("rule_id", Text, nullable=True),
    Column("requiredness", Text, nullable=False),
    Column("requirement_text", Text, nullable=False),
    Column("jd_locator_json", JSON, nullable=False),
    Column("disposition", Text, nullable=False),
    Column("rationale", Text, nullable=True),
    UniqueConstraint("evaluation_id", "ordinal"),
    CheckConstraint("ordinal >= 0", name="ordinal_nonneg"),
    CheckConstraint("requiredness IN ('required', 'preferred', 'bonus')", name="requiredness_enum"),
    CheckConstraint("disposition IN ('met', 'unmet', 'unknown')", name="disposition_enum"),
)

eligibility_support = Table(
    "eligibility_support",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("requirement_id", Integer, ForeignKey("eligibility_requirements.id"), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("profile_locator_json", JSON, nullable=False),
    Column("evidence_quote", Text, nullable=False),
    Column("support_kind", Text, nullable=False),
    UniqueConstraint("requirement_id", "ordinal"),
    # What a preflight reads to find a posting that moved country (`eligibility.posting_country`).
    # Created by `perf_support_posting_location`, declared here for the schema-drift check.
    Index("ix_eligibility_support_posting_location", "requirement_id",
          sqlite_where=text("support_kind = 'posting_location'")),
    CheckConstraint("ordinal >= 0", name="ordinal_nonneg"),
)

app_state = Table(
    "app_state",
    metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text, nullable=True),
)

scan_manifests = Table(
    "scan_manifests",
    metadata,
    # T353: what a scan was asked to do, written beside `insert_run`, so `run --continue-scan` can
    # tell a same-night retry of THIS scan from a different one. Keyed on the run: one scan per row.
    Column("run_id", Integer, ForeignKey("runs.id"), primary_key=True),
    Column("manifest_json", JSON, nullable=False),
    # Stamped by `finalize_run`. NULL means the scan never reached its counts: killed, aborted or
    # still running. `runs.boards_attempted` cannot say this, since it is 0 both at insert and for
    # an empty fleet.
    Column("scan_finalized_at", DateTime, nullable=True),
)

board_windows = Table(
    "board_windows",
    metadata,
    # T340/T348 (`scan/sweep.py`): one row per armed board, written in the same transaction as the
    # apply of a listing that DRAINED (nothing deferred, nothing failed, not refused by the empty
    # guard). Each instant is the start of the run that read it (`runs.started_at`) and only moves
    # forward. A row read under another board URL or listing gate key is not used: the board lists
    # in full, and that listing rewrites the row.
    Column("company_id", Integer, ForeignKey("companies.id"), primary_key=True),
    Column("board_url", Text, nullable=False),
    Column("gate_key", Text, nullable=False),
    # The last drained listing of either kind: a window starts here, less a day.
    Column("released_through", DateTime, nullable=False),
    # The last drained FULL listing: the sweep schedule's overdue rule reads it.
    Column("swept_through", DateTime, nullable=False),
)

http_cache = Table(
    "http_cache",
    metadata,
    Column("url", Text, primary_key=True),
    Column("etag", Text, nullable=True),
    Column("last_modified", Text, nullable=True),
    Column("fetched_at", DateTime, nullable=False),
    Column("status", Integer, nullable=False),
    # T355: the listing gate's key (`rank/listing_gate.listing_gate_key`) the validator was learned
    # under. NULL means stored before this column; a gating provider never reuses such a row.
    Column("gate_key", Text, nullable=True),
)

applications = Table(
    "applications",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("job_id", Integer, ForeignKey("jobs.id"), nullable=False),
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), nullable=True),
    Column("attempt_no", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("updated_at", DateTime, nullable=False),
    Column("submitted_at", DateTime, nullable=True),
    UniqueConstraint("job_id", "attempt_no"),
    CheckConstraint(
        "status IN ('interested', 'applied', 'interviewing', 'offer', 'rejected', 'withdrawn')",
        name="status_enum",
    ),
)

application_events = Table(
    "application_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("application_id", Integer, ForeignKey("applications.id"), nullable=False),
    Column("event_type", Text, nullable=False),
    Column("from_status", Text, nullable=True),
    Column("to_status", Text, nullable=True),
    Column("occurred_at", DateTime, nullable=False),
    Column("recorded_at", DateTime, nullable=False),
    Column("source", Text, nullable=False),
    Column("note", Text, nullable=True),
    Column("detail_json", JSON, nullable=True),
    Index("ix_application_events_application_id", "application_id", "id"),
    sqlite_autoincrement=True,
)

artifacts = Table(
    "artifacts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("job_id", Integer, ForeignKey("jobs.id"), nullable=True),
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), nullable=True),
    Column("application_id", Integer, ForeignKey("applications.id"), nullable=True),
    Column("kind", Text, nullable=False),
    Column("uri", Text, nullable=False),
    Column("content_hash", Text, nullable=True),
    Column("generator", Text, nullable=True),
    Column("generator_version", Text, nullable=True),
    Column("media_type", Text, nullable=True),
    Column("byte_size", Integer, nullable=True),
    Column("meta_json", JSON, nullable=True),
    Column("created_at", DateTime, nullable=False),
    # NULL = written before run attribution existed; never 0, never "run produced nothing".
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    Index("ix_artifacts_job_id", "job_id"),
)

artifact_derivations = Table(
    "artifact_derivations",
    metadata,
    Column("artifact_id", Integer, ForeignKey("artifacts.id"), primary_key=True),
    Column("parent_artifact_id", Integer, ForeignKey("artifacts.id"), primary_key=True),
    Column("relation", Text, primary_key=True),
    Column("created_at", DateTime, nullable=False),
)

# The kind catalog is closed: an out-of-catalog value is a failure, never a new bucket.
# Enforced twice on purpose — a typed UnknownIdentityKind at the computation site, and
# this CHECK at the store, so a direct INSERT cannot invent one either.
_IDENTITY_KIND_LIST = ", ".join(f"'{name}'" for name in IDENTITY_KIND_NAMES)

posting_identities = Table(
    "posting_identities",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("identity_key", Text, nullable=False),
    Column("algorithm_version", Text, nullable=False),
    Column("created_at", DateTime, nullable=False),
    UniqueConstraint("posting_id", "kind", "algorithm_version"),
    CheckConstraint(f"kind IN ({_IDENTITY_KIND_LIST})", name="identity_kind_enum"),
    # Carries the join's other two columns so the duplicate sweep reads no identity row at all.
    Index(
        "ix_posting_identities_key", "kind", "identity_key", "algorithm_version", "posting_id",
    ),
)

# Both catalogs are closed, and both are enforced twice: typed at the write site
# (core/ledger.py's UnknownDisposition / UnknownDispositionReason) and again here, so a direct
# INSERT cannot invent a bucket either.
_DISPOSITION_LIST = ", ".join(f"'{name}'" for name in DISPOSITIONS)
_REASON_LIST = ", ".join(f"'{name}'" for name in REASON_NAMES)
_PERMANENT_LIST = ", ".join(f"'{name}'" for name in sorted(PERMANENT_DISPOSITIONS))

job_dispositions = Table(
    "job_dispositions",
    metadata,
    # One row per job, upserted — the spec asks for monotonic UPSERTS, and an append-only log
    # cannot be upserted (P6 slice 2 design §2.1). The append-only trail lives in
    # job_grouping_events, which is the half that mutates a key another table reads.
    Column("job_id", Integer, ForeignKey("jobs.id"), primary_key=True),
    Column("disposition", Text, nullable=False),
    Column("reason", Text, nullable=False),
    # NOT NULL exactly for the permanent tier; NULL exactly for `seen`. Of the three CHECKs below,
    # the permanence one is the spec's "built/skipped permanent and seen TTL'd" plus "a
    # policy-version stamp on permanent dispositions", expressed where a caller cannot forget it.
    Column("policy_version", Text, nullable=True),
    Column("expires_at", DateTime, nullable=True),
    # Set by the drain instead of deleting the row, so draining a bucket does not erase it.
    Column("reopened_at", DateTime, nullable=True),
    Column("first_decided_at", DateTime, nullable=False),
    Column("decided_at", DateTime, nullable=False),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    CheckConstraint(f"disposition IN ({_DISPOSITION_LIST})", name="disposition_enum"),
    CheckConstraint(f"reason IN ({_REASON_LIST})", name="disposition_reason_enum"),
    # Both tiers stated explicitly. A single biconditional
    # `(disposition IN permanent) = (policy_version IS NOT NULL AND expires_at IS NULL)` looks
    # equivalent and is not: it admits `(seen, NULL, NULL)` — a `seen` row with NO TTL, which
    # suppresses forever and which `stale_dispositions` cannot even list, because that read keys on
    # a non-NULL policy_version — and `(seen, stamp, TTL)`. Do not "simplify" this back; the store
    # tests will catch it, but the reason is not obvious from the predicate.
    CheckConstraint(
        f"(disposition IN ({_PERMANENT_LIST})"
        " AND policy_version IS NOT NULL AND expires_at IS NULL)"
        f" OR (disposition NOT IN ({_PERMANENT_LIST})"
        " AND policy_version IS NULL AND expires_at IS NOT NULL)",
        name="permanence_wellformed",
    ),
    Index("ix_job_dispositions_expires_at", "expires_at"),
)


# A posting URL one lane discovered and CANNOT resolve itself, kept so a resolver lane can read
# it in a later run.
#
# It exists because tier-D vendors (Hireology, CareerPlug, Paylocity, JazzHR, Breezy, iCIMS on a
# custom domain, Oracle HCM) are per-tenant with NO cross-tenant search, so an adapter is only
# half a lane — the other half is where the tenant identifier comes from (D-413). The binding
# constraint measured there is the SEED, not the adapter: of 39 tier-D misses only 6 have a
# seeded posting URL and 18 have no seed at all. A discovering lane and a resolving lane
# therefore cannot be the same lane and generally do not run in the same stage pass, which is
# why this is a table and not a value passed between them.
#
# `url` is UNIQUE and the first discoverer keeps the row, the same rule and the same reason as
# `upsert_lane_company`: rewriting `discovered_by` would make the store's own account of where
# something came from a lie, and the prior value is unrecoverable once overwritten.
#
# `host` is the seed's ROUTE, derived from the URL at record time and never supplied by the
# caller. Without it the table is one undifferentiated pool, and a resolver asking for a bounded
# number of seeds draws whatever is oldest: a JSON-LD resolver taking one seed a run can be
# handed an Oracle HCM URL every run while Hireology starves forever, or can charge an attempt
# against a seed that belongs to a resolver nobody has written yet. `discovered_by` cannot route
# it, because the same discovering lane produces seeds for every vendor.
#
# The HOST rather than a vendor enum, and that choice is load-bearing: a host is a FACT about the
# URL, so the discovering lane needs to know nothing about which resolver will claim it, and a new
# resolver is a new host set on the reader rather than a migration and a catalog bump. It also
# handles the custom-domain case that a vendor enum handles badly — `careers.garmin.com` is iCIMS
# and `k2j-marketing-partners-llc.careerplug.com` is CareerPlug, and each resolver lists the exact
# hosts its own strategy table covers.
#
# `attempts` is the seed's own bound. A seed that no resolver can ever turn into a posting — an
# expired requisition, a vendor that changed its markup — would otherwise cost one GET every run
# forever, which is a cost leak with no drain. The RESOLVER owns the ceiling, not this table:
# what belongs here is only the counter it reads.
#
# `resolved_at` is set rather than the row being deleted, matching `job_dispositions.reopened_at`
# — draining a bucket must not erase the evidence that it held something.
lane_seeds = Table(
    "lane_seeds",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("url", Text, nullable=False),
    Column("host", Text, nullable=False),
    Column("discovered_by", Text, nullable=False),
    Column("first_seen_run_id", Integer, ForeignKey("runs.id"), nullable=False),
    Column("first_seen_at", DateTime, nullable=False),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("last_attempt_run_id", Integer, ForeignKey("runs.id"), nullable=True),
    Column("last_attempt_at", DateTime, nullable=True),
    Column("resolved_at", DateTime, nullable=True),
    UniqueConstraint("url"),
    # The resolver's read is "unresolved, on one of MY hosts, under the attempt ceiling", and the
    # index is in that order. `resolved_at` leads because it is the selective half — every seed a
    # resolver succeeds on leaves the candidate set permanently — then `host`, which is what makes
    # one resolver's scan proportional to its own backlog rather than to the whole table.
    Index("ix_lane_seeds_resolved_at_host_attempts", "resolved_at", "host", "attempts"),
)

quarantined_bodies = Table(
    "quarantined_bodies",
    metadata,
    # Keyed on the VERSION, not the posting and not the job. The defect is a property of one
    # acquired document: `posting_versions` is immutable, so a quarantine scoped to it can
    # never be silently invalidated by a later scan rewriting `postings.body_text` underneath
    # it, and a posting whose employer later publishes real text re-enters through its NEW
    # version without anything having to forget this one.
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), primary_key=True),
    Column("posting_id", Integer, ForeignKey("postings.id"), nullable=False),
    # The DISTINCT catalog markers that fired, as data. The reason this row exists is never
    # re-derived by string-matching a message (`lanes.quality.ForeignBodyText` carries the same
    # tuple at the raise site).
    Column("markers_json", JSON, nullable=False),
    # Which version of the closed marker catalog judged it — audit metadata only, not a re-entry
    # path. The drain re-runs the current detector against each held body, and the corpus re-sweep
    # keys on `body_precondition_checks.catalog_fingerprint` — never on this integer.
    Column("catalog_version", Integer, nullable=False),
    Column("quarantined_at", DateTime, nullable=False),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True),
    # Set by the drain instead of deleting the row — the same choice `job_dispositions` makes,
    # for the same reason: draining a bucket must not erase the record that it ever held
    # anything.
    Column("reopened_at", DateTime, nullable=True),
    # The most recent drain of a body that has since been held AGAIN. `record_quarantine` clears
    # `reopened_at` on a re-quarantine (readers key on it being NULL to mean "held"), so without
    # this the drain would vanish from the store. NULL = never re-held after a drain (T319).
    Column("last_drained_at", DateTime, nullable=True),
    Index("ix_quarantined_bodies_reopened_at", "reopened_at"),
)

# T354. One row per listing whose detail has not landed: keyed on
# `(company_id, provider_posting_id)`, it is NOT a `postings` row, so ranking, eligibility and
# delivery never see a posting with no evidence. `listing_json` is the listing row as served —
# what a provider's `parse_posting(host, site, row, detail)` needs beside the detail — which is
# what lets a retry re-read the detail directly without the listing ever naming the row again.
#
# The drain is designed with the quarantine: a detail retry rides on the board's own scan
# (`BoardRequest.pending_details`), after the board's new rows, under its cooldown and age
# bound (`providers.workday`); the record drops when the detail answers gone, when the bound
# runs out, or when a full sweep no longer lists the id (`scan.apply`). `first_seen_at` and
# `last_seen_at` are LISTING sightings, NEVER detail-read times: a healed detail takes them,
# because a detail read is not a sighting — the rule `scan.apply.apply_refetched` already
# follows. The wipe is a real DELETE (unlike `job_dispositions`/`quarantined_bodies`, which
# set a timestamp): a pending record is transient acquisition state, and its absence IS the
# drain's answer, which the next scan reads.
pending_details = Table(
    "pending_details",
    metadata,
    Column("company_id", Integer, ForeignKey("companies.id"), nullable=False),
    Column("provider_posting_id", Text, nullable=False),
    # The listing row as served, as JSON. Provider's own shape (Workday's `externalPath`,
    # title, locations, postedOn...), stored verbatim so a retry needs no listing.
    Column("listing_json", JSON, nullable=False),
    Column("kind", Text, nullable=False),
    # The first LISTING sighting of this id, ever. The healed posting's `first_seen_at`.
    Column("first_seen_at", DateTime, nullable=False),
    # The latest LISTING sighting. The healed posting's `last_seen_at` until one lands in
    # a listing proper.
    Column("last_seen_at", DateTime, nullable=False),
    # Nights whose detail try FAILED (a deferred night never counts: nothing was asked).
    Column("failed_nights", Integer, nullable=False, default=0),
    # The last detail try and its typed HTTP status (None = transport, or not tried yet).
    Column("last_tried_at", DateTime, nullable=True),
    Column("last_status", Integer, nullable=True),
    PrimaryKeyConstraint("company_id", "provider_posting_id"),
    CheckConstraint("kind IN ('failed', 'deferred')", name="kind_enum"),
    Index("ix_pending_details_company", "company_id"),
)

body_precondition_checks = Table(
    "body_precondition_checks",
    metadata,
    # One row per posting version that has been judged by the lane-body precondition, PASS or
    # FAIL. The failures also get a `quarantined_bodies` row; this table exists for the PASSES,
    # and that is the whole point of it: without a durable record of a successful check, a
    # catalog edit could never re-reach a body that had already been evaluated, because
    # `_pending` excludes anything carrying a current-identity evaluation. The catalog version
    # would then be decorative — a one-line marker edit leaving stored bodies governed
    # indefinitely by the semantics of whatever catalog happened to run first.
    Column("posting_version_id", Integer, ForeignKey("posting_versions.id"), primary_key=True),
    # The EXECUTABLE identity of the detector (`lanes.quality.catalog_fingerprint`), not the
    # hand-maintained `FOREIGN_BODY_CATALOG_VERSION`. A digest of the markers and the threshold,
    # so adding, removing or editing a marker invalidates every check whether or not anybody
    # remembered to bump the version. Forgetting the bump is the failure this column removes.
    Column("catalog_fingerprint", Text, nullable=False),
    Column("checked_at", DateTime, nullable=False),
    Index("ix_body_precondition_checks_fingerprint", "catalog_fingerprint"),
)
