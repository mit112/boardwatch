"""Read the persisted, evidence-linked audit for one posting, for the `show` render.

This never evaluates. It reads the newest stored evaluation for the posting and rebuilds a
render-ready view from it. Two rules make the view honest rather than merely present:

- The JD quote is sliced from the evaluated version's `posting_versions.body_text`, which is
  immutable, never from `postings.body_text`, which a scan rewrites in place. A stored span
  garbles the instant it is sliced from the wrong string.
- Labels are version-gated (D-P2-21). When the frozen rules snapshot's catalog version still
  matches the live catalog, the stored requirement text IS a current label; when it does not,
  the current vocabulary can no longer be trusted to name the old rule, so the raw composite
  rule_id is shown with an explicit note instead.

A closed posting is the one deliberate exception: it renders its newest historical evaluation
and is never freshly evaluated (D-P2-9), so this reader falls back to the newest stored
deterministic row rather than expecting a current-version, current-engine one.

`load_llm_audit` is a separate, additive read for the opt-in LLM lane (D-P3-13): it looks up
the newest `engine_kind='llm'` row for the posting's current version and reuses the same
`AuditView` shape so the `show` render can label it advisory next to the deterministic
verdict. It never touches the deterministic query path above.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Connection, Select, and_, select

from boardwatch.eligibility.catalog import RulesCatalog
from boardwatch.eligibility.engine import ENGINE_KIND, engine_version
from boardwatch.store.eligibility import get_requirements, get_support_bulk
from boardwatch.store.queries import current_posting_versions
from boardwatch.store.tables import (
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_snapshots,
    posting_versions,
    postings,
)

#: The input's rules snapshot, by hash. An outer join: an input whose snapshot row is missing still
#: renders its evaluation, with the catalog-mismatch label, rather than vanishing from `show`.
_rules_snapshot = eligibility_snapshots.alias("rules_snapshot")
_RULES_SNAPSHOT_ON = and_(
    _rules_snapshot.c.kind == "rules", _rules_snapshot.c.hash == eligibility_inputs.c.rules_hash
)


@dataclass(frozen=True)
class AuditSupport:
    profile_locator: dict[str, Any]
    evidence_quote: str
    support_kind: str


@dataclass(frozen=True)
class AuditRequirement:
    rule_id: str | None
    label: str
    requiredness: str
    disposition: str
    rationale: str | None
    quote: str
    support: tuple[AuditSupport, ...]
    #: Where `quote` starts in the judged body, in characters. The same words can stand in a posting
    #: twice, and only the offset says which of them the rule read. None when there is no quote.
    quote_start: int | None = None


class VerdictPresentation(StrEnum):
    """A presentation-only classification derived from `verdict` and `requirements`. It never
    feeds back into engine logic and never changes the stored `verdict`. For an `eligible`
    verdict it distinguishes three cases ("no flags" != cleared, CLAUDE.md; detect.py:27, P2
    item 6):

    - zero requirement rows fired at all (`ELIGIBLE_NO_RULES_APPLIED`);
    - one or more rows fired and EVERY one disposed `met` (`ELIGIBLE_CLEARED`);
    - one or more rows fired but at least one is NOT `met` — a non-blocking `preference`-family
      `unmet`/`unknown` row that did not stop the verdict, per D-035's five still-`preference`
      families (`ELIGIBLE_MIXED`). Rendering this the same as `ELIGIBLE_CLEARED` would claim a
      row is cleared when it is not — the exact overclaim this item exists to kill.
    """

    ELIGIBLE_CLEARED = "eligible_cleared"
    ELIGIBLE_MIXED = "eligible_mixed"
    ELIGIBLE_NO_RULES_APPLIED = "eligible_no_rules_applied"
    INELIGIBLE = "ineligible"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class AuditView:
    verdict: str
    captured_at: datetime
    is_historical: bool
    catalog_version_matches: bool
    requirements: tuple[AuditRequirement, ...]

    @property
    def met_count(self) -> int:
        """How many fired requirement rows are actually disposed `met` — the honest count
        behind "cleared", never all rows regardless of disposition."""
        return sum(1 for req in self.requirements if req.disposition == "met")

    @property
    def presentation(self) -> VerdictPresentation:
        if self.verdict != "eligible":
            return VerdictPresentation(self.verdict)
        if not self.requirements:
            return VerdictPresentation.ELIGIBLE_NO_RULES_APPLIED
        if self.met_count == len(self.requirements):
            return VerdictPresentation.ELIGIBLE_CLEARED
        return VerdictPresentation.ELIGIBLE_MIXED


def load_audit(
    conn: Connection,
    posting_id: int,
    catalog: RulesCatalog,
    *,
    profile_hash: str | None = None,
    rules_hash: str | None = None,
) -> AuditView | None:
    """The stored evaluation for `posting_id`, rebuilt for rendering, or None.

    When the caller passes the current profile's (profile_hash, rules_hash), an OPEN posting
    renders the evaluation THAT identity produced for its current version, so `show` agrees
    with `top` after a fact or policy change. Otherwise, and for closed postings, it falls
    back to the newest stored deterministic evaluation, flagged historical whenever it is not
    the current profile's current-version, current-engine row. Closed postings are never
    re-evaluated (D-P2-9); this reader is read-only, so that exception is honoured by
    construction.
    """
    status = conn.execute(
        select(postings.c.status).where(postings.c.id == posting_id)
    ).scalar_one_or_none()
    if status is None:
        return None

    current = current_posting_versions(conn, [posting_id]).get(posting_id)
    identity_given = profile_hash is not None and rules_hash is not None

    def _eval_base() -> Select[Any]:  # a local query builder, not a public interface
        return (
            select(
                eligibility_evaluations.c.id,
                eligibility_evaluations.c.verdict,
                eligibility_evaluations.c.engine_version,
                eligibility_inputs.c.posting_version_id,
                _rules_snapshot.c.snapshot_json.label("rules_snapshot_json"),
            )
            .join(
                eligibility_inputs,
                eligibility_evaluations.c.input_id == eligibility_inputs.c.id,
            )
            .join(
                posting_versions,
                eligibility_inputs.c.posting_version_id == posting_versions.c.id,
            )
            .outerjoin(_rules_snapshot, _RULES_SNAPSHOT_ON)
        )

    newest = None
    is_historical = True
    if identity_given and status == "open" and current is not None:
        newest = conn.execute(
            _eval_base().where(
                posting_versions.c.id == current.posting_version_id,
                eligibility_inputs.c.profile_hash == profile_hash,
                eligibility_inputs.c.rules_hash == rules_hash,
                eligibility_evaluations.c.engine_kind == ENGINE_KIND,
                eligibility_evaluations.c.engine_version == engine_version(),
            )
        ).one_or_none()
        if newest is not None:
            is_historical = False
    if newest is None:
        # Deterministic rows only, as above: a final-gate or advisory row is `engine_kind='llm'`
        # and is read by `load_llm_audit`, never here. Without this a closed lead whose newest row
        # is the gate's showed that row's empty chain, and its named abstains vanished.
        newest = conn.execute(
            _eval_base()
            .where(
                posting_versions.c.posting_id == posting_id,
                eligibility_evaluations.c.engine_kind == ENGINE_KIND,
            )
            .order_by(eligibility_evaluations.c.id.desc())
            .limit(1)
        ).one_or_none()
        if newest is None:
            return None
        is_historical = identity_given or not (
            status == "open"
            and current is not None
            and newest.posting_version_id == current.posting_version_id
            and newest.engine_version == engine_version()
        )

    version = conn.execute(
        select(posting_versions.c.body_text, posting_versions.c.captured_at).where(
            posting_versions.c.id == newest.posting_version_id
        )
    ).one()
    body_text = str(version.body_text)
    rules_snapshot = newest.rules_snapshot_json or {}
    catalog_version_matches = rules_snapshot.get("catalog_version") == catalog.version

    requirements: list[AuditRequirement] = []
    req_rows = get_requirements(conn, int(newest.id))
    support_by_req = get_support_bulk(conn, [int(req.id) for req in req_rows])
    for req in req_rows:
        raw_span = (req.jd_locator_json or {}).get("span")
        quote = ""
        quote_start: int | None = None
        # A malformed locator must not crash this read: the eval tables are append-only and
        # trigger-guarded, so a poison row could never be corrected, only superseded.
        if isinstance(raw_span, list) and len(raw_span) == 2:
            try:
                quote = body_text[int(raw_span[0]) : int(raw_span[1])]
                quote_start = int(raw_span[0]) if quote else None
            except (TypeError, ValueError):
                quote = ""
        if catalog_version_matches:
            label = req.requirement_text
        else:
            label = f"{req.rule_id} (catalog version no longer present)"
        support = tuple(
            AuditSupport(
                profile_locator=sup.profile_locator_json or {},
                evidence_quote=str(sup.evidence_quote),
                support_kind=str(sup.support_kind),
            )
            for sup in support_by_req.get(int(req.id), ())
        )
        requirements.append(
            AuditRequirement(
                rule_id=req.rule_id,
                label=label,
                requiredness=req.requiredness,
                disposition=req.disposition,
                rationale=req.rationale,
                quote=quote,
                support=support,
                quote_start=quote_start,
            )
        )

    return AuditView(
        verdict=str(newest.verdict),
        captured_at=version.captured_at,
        is_historical=is_historical,
        catalog_version_matches=catalog_version_matches,
        requirements=tuple(requirements),
    )


def load_llm_audit(conn: Connection, posting_id: int, catalog: RulesCatalog) -> AuditView | None:
    """The newest opt-in `engine_kind='llm'` evaluation for posting_id's current version.

    Additive and read-only: absent whenever the opt-in lane has never run for this
    posting, or the posting has no current version. The result reuses `AuditView` so the
    `show` render can label it advisory (D-P3-13) beside the deterministic verdict, but
    this function never feeds into, or is fed by, `load_audit`'s deterministic query.
    """
    current = current_posting_versions(conn, [posting_id]).get(posting_id)
    if current is None:
        return None

    newest = conn.execute(
        select(
            eligibility_evaluations.c.id,
            eligibility_evaluations.c.verdict,
            _rules_snapshot.c.snapshot_json.label("rules_snapshot_json"),
        )
        .join(
            eligibility_inputs,
            eligibility_evaluations.c.input_id == eligibility_inputs.c.id,
        )
        .outerjoin(_rules_snapshot, _RULES_SNAPSHOT_ON)
        .where(
            eligibility_inputs.c.posting_version_id == current.posting_version_id,
            eligibility_evaluations.c.engine_kind == "llm",
            # Scope to the advisory extract_llm lane's 'llm:' prefix so a final-gate row
            # ('final_gate:...', also engine_kind='llm') is never mislabeled as advisory.
            eligibility_evaluations.c.engine_version.like("llm:%"),
        )
        .order_by(eligibility_evaluations.c.id.desc())
        .limit(1)
    ).one_or_none()
    if newest is None:
        return None

    version = conn.execute(
        select(posting_versions.c.body_text, posting_versions.c.captured_at).where(
            posting_versions.c.id == current.posting_version_id
        )
    ).one()
    body_text = str(version.body_text)
    rules_snapshot = newest.rules_snapshot_json or {}
    catalog_version_matches = rules_snapshot.get("catalog_version") == catalog.version

    requirements: list[AuditRequirement] = []
    req_rows = get_requirements(conn, int(newest.id))
    support_by_req = get_support_bulk(conn, [int(req.id) for req in req_rows])
    for req in req_rows:
        raw_span = (req.jd_locator_json or {}).get("span")
        quote = ""
        if isinstance(raw_span, list) and len(raw_span) == 2:
            try:
                quote = body_text[int(raw_span[0]) : int(raw_span[1])]
            except (TypeError, ValueError):
                quote = ""
        # Unlike load_audit's deterministic rows, an LLM requirement always carries
        # rule_id=None (extract_llm._requirement_for_span never sets one): there is no
        # catalog-backed identity to lose on a version mismatch, so the label is always
        # the stored requirement_text (the grounded JD quote), never the rule_id
        # fallback, which would render the literal "None (catalog version no longer
        # present)".
        label = req.requirement_text
        support = tuple(
            AuditSupport(
                profile_locator=sup.profile_locator_json or {},
                evidence_quote=str(sup.evidence_quote),
                support_kind=str(sup.support_kind),
            )
            for sup in support_by_req.get(int(req.id), ())
        )
        requirements.append(
            AuditRequirement(
                rule_id=req.rule_id,
                label=label,
                requiredness=req.requiredness,
                disposition=req.disposition,
                rationale=req.rationale,
                quote=quote,
                support=support,
            )
        )

    return AuditView(
        verdict=str(newest.verdict),
        captured_at=version.captured_at,
        is_historical=False,
        catalog_version_matches=catalog_version_matches,
        requirements=tuple(requirements),
    )
