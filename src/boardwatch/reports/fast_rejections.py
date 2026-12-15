"""Fast rejections: a review list of possible unstated requirements (T400).

An answer within about two days of submitting usually comes from an automated screen, often a
knockout question the JD never states. For each such rejection this lists the rules of the
posting's eligibility chain that ABSTAINED, and the profile facts they lacked, so the person can
add a fact or the maintainer can add a catalog pattern through the corpus process.

**It is never a verdict.** Nothing here is `INELIGIBLE`, nothing changes a rank, and an `unmet`
rule is never listed: an ineligible rule already has its JD span, and what this looks for is a
requirement nobody could decide. It is a discovery tool, like a silence audit.

**Population.** The applications `outcomes.load_records` reads, each by its current cycle. A
fast rejection is a cycle that entered as `applied` with a known submission time (not an undated
import), whose FIRST answer is a move to `rejected`, dated (T397's `occurred_at`) within
`FAST_REJECTION_HOURS` of that submission, and not written by an import. A rejection after an
interview is a human answer first and is not listed. A rejection recorded with no date carries
the moment it was clicked, so one clicked more than two days after submitting falls outside the
window by construction.

**The chain** is `eligibility.audit.load_audit`, the reader the detail pane uses: the current
profile's evaluation of an open posting's current version, else the newest stored one, flagged
historical (a rejected posting is often closed). A posting with no stored evaluation is listed
and counted apart, never folded into a family count.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, select

from boardwatch.core.settings import Settings
from boardwatch.eligibility.audit import AuditView, load_audit
from boardwatch.eligibility.catalog import RulesCatalog, load_rules
from boardwatch.eligibility.preflight import current_identity
from boardwatch.reports.outcomes import RESPONSE_STATUSES, Event, Record, load_records
from boardwatch.store.lead_aging_queries import IMPORT_SOURCE
from boardwatch.store.tables import applications, companies, posting_versions, postings

#: An automated screen answers inside two days.
FAST_REJECTION_HOURS = 48
#: A date given rather than clicked is recorded at least ~12 h after its stamp (`_is_day_dated`);
#: a click's two stamps are one write apart. An hour sits between the two by orders of magnitude.
_DAY_DATED_MIN_GAP = timedelta(hours=1)
WORDING = "possible unstated requirement"
_MISSING = "missing_profile_field:"


@dataclass(frozen=True)
class FastRejection:
    application_id: int
    posting_id: int | None
    title: str | None
    company: str | None
    hours_to_rejection: float
    #: "current", "historical", or None when no evaluation is stored for the posting.
    evaluation: str | None
    abstains: list[dict[str, Any]]


def select_fast_rejections(records: Iterable[Record]) -> list[tuple[Record, float]]:
    """(record, hours from submission to rejection) for each fast rejection, in record order."""
    out = []
    for record in records:
        events = record.events
        if record.undated_import or not events or events[0].to_status != "applied":
            continue
        answers = sorted(
            (e for e in events[1:] if e.to_status in RESPONSE_STATUSES),
            key=lambda e: e.occurred_at,
        )
        if not answers or answers[0].to_status != "rejected" or answers[0].source == IMPORT_SOURCE:
            continue
        # Calendar math for two day-dated entries, real elapsed time otherwise (owner ruling
        # 2026-12-14, group D follow-up 15): two local noons two days apart read 48 h in any
        # season, where UTC would read 47 h or 49 h across a DST change; and a clicked submission
        # and answer in the fall-back repeated hour are 20 real minutes apart, where the wall
        # clock reads negative and would drop a real rejection. Applying either measure to the
        # other pair is the defect this rule replaces.
        elapsed = _elapsed(events[0], answers[0])
        if timedelta(0) <= elapsed <= timedelta(hours=FAST_REJECTION_HOURS):
            out.append((record, elapsed.total_seconds() / 3600))
    return out


def _elapsed(submitted: Event, answered: Event) -> timedelta:
    """Submission to first answer: local calendar days x 24 h when both were day-dated, else the
    real elapsed time between the two naive-UTC instants (no wall-clock conversion)."""
    if _is_day_dated(submitted) and _is_day_dated(answered):
        days = (_local_day(answered.occurred_at) - _local_day(submitted.occurred_at)).days
        return timedelta(days=days)
    return answered.occurred_at - submitted.occurred_at


def _is_day_dated(event: Event) -> bool:
    """Whether this event's `occurred_at` is a day the person gave, not a moment they clicked.

    The store keeps no flag for it (`application_events` has no such column, and the
    `detail_json` a dated move carries names only a stage or a revert), so it is read the way
    `status_change_fields` wrote it: a past day is stamped at that day's local noon, recorded
    when the person logged it. The check needs both halves. Noon alone would read a genuine
    click made near noon as a date; a late entry alone would read a date clamped up to an evening
    submission, which sits at no noon. A click's occurred and recorded stamps are one write
    apart, while a given day is recorded at least ~12 h after its noon stamp - an hour separates
    the two by orders of magnitude, and an import's undated import is already excluded above.
    """
    if event.recorded_at - event.occurred_at < _DAY_DATED_MIN_GAP:
        return False
    local = _local(event.occurred_at)
    return (local.hour, local.minute, local.second, local.microsecond) == (12, 0, 0, 0)


def _local(moment: datetime) -> datetime:
    """A naive-UTC instant as this machine's naive local wall-clock time."""
    return moment.replace(tzinfo=UTC).astimezone().replace(tzinfo=None)


def _local_day(moment: datetime) -> datetime:
    """A naive-UTC instant's local calendar day, as a naive midnight for subtraction."""
    local_day = moment.replace(tzinfo=UTC).astimezone().date()
    return datetime(local_day.year, local_day.month, local_day.day)


def abstains(audit: AuditView) -> list[dict[str, Any]]:
    """The audit's abstaining rules: a rule's row disposed `unknown`. `met` and `unmet` rows are
    never read, and a row with no rule is a coverage term, not a rule."""
    out = []
    for req in audit.requirements:
        if req.rule_id is None or req.disposition != "unknown":
            continue
        reason = req.rationale
        missing = (
            reason[len(_MISSING):] if reason is not None and reason.startswith(_MISSING) else None
        )
        out.append({
            "rule_id": req.rule_id,
            "family": req.rule_id.split(":", 1)[0],
            "requiredness": req.requiredness,
            "missing_fact": missing,
            "reason": reason,
        })
    return out


def fast_rejections_report(rows: Sequence[FastRejection]) -> dict[str, Any]:
    """The list and, per rule family, how many fast rejections it abstained on, over those with a
    stored evaluation. A family counts once per rejection however many of its rules abstained."""
    evaluated = [r for r in rows if r.evaluation is not None]
    families = Counter(family for r in evaluated for family in {a["family"] for a in r.abstains})
    return {
        "window_hours": FAST_REJECTION_HOURS,
        "wording": WORDING,
        "listed": len(rows),
        "with_evaluation": len(evaluated),
        "without_evaluation": len(rows) - len(evaluated),
        # Of `with_evaluation`, how many are an earlier profile's or catalog's: the family counts
        # mix them, so the aggregate says how many (group D follow-up 17).
        "historical_evaluation": sum(r.evaluation == "historical" for r in evaluated),
        "families": [
            {"family": family, "rejections": n}
            for family, n in sorted(families.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "rows": [asdict(r) for r in rows],
    }


def load_fast_rejections(
    conn: Connection,
    records: Iterable[Record],
    catalog: RulesCatalog,
    identity: tuple[str, str] | None,
) -> dict[str, Any]:
    """`fast_rejections_report` over the store: each listed application's posting (the version it
    was sent against) and that posting's eligibility chain. Read-only."""
    listed = select_fast_rejections(records)
    ids = [r.application_id for r, _h in listed]
    postings_by_app: dict[int, Any] = {}
    named_by_job: dict[int, Any] = {}
    if ids:
        for row in conn.execute(
            select(applications.c.id, posting_versions.c.posting_id, postings.c.title,
                   companies.c.name.label("company"))
            .join(posting_versions, posting_versions.c.id == applications.c.posting_version_id)
            .join(postings, postings.c.id == posting_versions.c.posting_id)
            .join(companies, companies.c.id == postings.c.company_id)
            .where(applications.c.id.in_(ids))
        ):
            postings_by_app[int(row.id)] = row
        # An application with no recorded version (an import) is named by its job's posting, the
        # lowest id of several. Nothing says which version was sent, so it carries no evaluation.
        unversioned = [i for i in ids if i not in postings_by_app]
        if unversioned:
            for row in conn.execute(
                select(applications.c.id, postings.c.id.label("posting_id"), postings.c.title,
                       companies.c.name.label("company"))
                .join(postings, postings.c.job_id == applications.c.job_id)
                .join(companies, companies.c.id == postings.c.company_id)
                .where(applications.c.id.in_(unversioned))
                .order_by(postings.c.id.desc())
            ):
                named_by_job[int(row.id)] = row  # the last write, so the lowest id, wins
    profile_hash, rules_hash = identity if identity is not None else (None, None)
    rows = []
    for record, hours in listed:
        posting = postings_by_app.get(record.application_id)
        named = posting if posting is not None else named_by_job.get(record.application_id)
        audit = None if posting is None else load_audit(
            conn, int(posting.posting_id), catalog,
            profile_hash=profile_hash, rules_hash=rules_hash,
        )
        rows.append(FastRejection(
            application_id=record.application_id,
            posting_id=None if named is None else int(named.posting_id),
            title=None if named is None else str(named.title),
            company=None if named is None else str(named.company),
            hours_to_rejection=hours,
            evaluation=None if audit is None else (
                "historical" if audit.is_historical else "current"
            ),
            abstains=[] if audit is None else abstains(audit),
        ))
    return fast_rejections_report(rows)


def fast_rejections_payload(conn: Connection, settings: Settings) -> dict[str, Any]:
    """The report as `stats outcomes --fast-rejections` and `GET /api/fast-rejections` serve it:
    the catalog and the live profile's identity, as the detail pane loads them. Raises
    `ProfileRowInvalid` on an unusable profile row, which each caller reports its own way."""
    catalog = load_rules(settings.config_dir)
    identity = current_identity(conn, settings, catalog=catalog)
    return load_fast_rejections(conn, load_records(conn), catalog, identity)
