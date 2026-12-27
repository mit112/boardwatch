"""One configuration snapshot per run: every input that decides what a projected résumé says,
resolved once.

A projection is produced one posting at a time today, so each invocation loading its own taxonomy
was harmless. An unattended run produces many, and then it is not: the pool alone is not enough to
pin behaviour. `select` scores through the taxonomy AND the equivalence table, and persona
application reads the persona registry, so a run that freezes only the pool can still build lead 2
under rules lead 1 was not built under — a stale *transformation*, which no digest or hash over the
pool or the résumé bytes can detect.

`load_taxonomy` is imported by name here, exactly as `projection/posting.py` does. A test that
wants to count loads must patch `boardwatch.projection.run.load_taxonomy`; patching
`boardwatch.extract.taxonomy` leaves this already-bound name untouched (the same
resolution-at-call-time subtlety `tailor/plan.py:94` records for `effective_skills`).

Nothing here is caught. See `resolve_projection_run`.

This module also holds the two closed catalogs that classify those failures, and the one table
that maps every `ProjectionIssue` into exactly one of them. There are TWO catalogs because the
units differ: a `ProjectionAvailability` other than `AVAILABLE` is decided once and refuses the
whole run before any lead earns a ledger disposition, while a `ProjectionLeadOutcome` skips one
lead and the run continues. A single catalog cannot reconcile its own counts — "12 leads skipped"
and "the run never started" are not the same number of anything.

`project_for_posting` is the per-lead half, and lives here rather than in the CLI because it has
two callers: `boardwatch resume project` and the unattended pipeline. It consumes `ctx.pool` and
never calls `project_pool` itself — one bundle revision and one configuration serve every lead in
a run, and a per-lead re-resolve would make that invariant decorative.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from sqlalchemy import Engine

from boardwatch.core.lineage import ResumeSourceLineage
from boardwatch.core.settings import Settings
from boardwatch.extract.taxonomy import Taxonomy, TaxonomyError, load_taxonomy
from boardwatch.profile_bundle.errors import ProfileBundleError
from boardwatch.projection.errors import ProjectionError, ProjectionIssue, raise_violation
from boardwatch.projection.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ProjectionManifest,
    manifest_bytes,
)
from boardwatch.projection.persona_preflight import reject_entry_declaring_personas
from boardwatch.projection.pool import ProjectionPool, project_pool
from boardwatch.projection.posting import posting_context
from boardwatch.projection.scoring import (
    COVERAGE_ORDER_ID,
    DEFAULT_SCORER_ID,
    SCORERS,
    EntryScorer,
    shown_skills,
)
from boardwatch.projection.select import SelectionResult, select
from boardwatch.projection.serialize import resume_document_bytes
from boardwatch.reports.resume_gate import GateResult, evaluate_compile
from boardwatch.tailor.equivalences import EquivalenceError, EquivalenceTable, load_equivalences
from boardwatch.tailor.model import Entry, Resume
from boardwatch.tailor.persona import PersonaError, load_personas
from boardwatch.tailor.render.latex import LatexRenderer, TemplateArtifactError
from boardwatch.tailor.render.outcome import CompileOutcome, CompileReason, CompileRunner

#: The two files one projected lead writes, side by side. Named here rather than at each caller:
#: the pipeline (which reads them back) and the CLI (which echoes them) must agree, and a second
#: spelling of either is a silent divergence.
RESUME_FILENAME = "resume.projected.yaml"
MANIFEST_FILENAME = "projection-manifest.json"


@dataclass(frozen=True)
class ProjectionRunContext:
    """Every input that decides what a projected résumé says, resolved once per run.

    The pool alone is not enough. `select` scores through the taxonomy and equivalence table, and
    `apply_persona` reads the registry, so a run holding one pool and reloading the rest can still
    produce two leads built under different rules.

    `persona_registry_version` is carried instead of the registry itself: nothing downstream of
    this snapshot selects a persona by reading the registry object — the version is what a lineage
    record needs, and holding the object would invite a second, unfrozen read of it.
    """

    pool: ProjectionPool
    scorer: EntryScorer
    scorer_id: str
    taxonomy: Taxonomy
    table: EquivalenceTable
    persona_registry_version: str
    as_of: date
    # What each page-fit preview measured, by its whole LaTeX source (T522). A preview is a subset
    # of the pool and holds nothing of the job, so most leads of a run ask for the same few.
    previews: dict[str, CompileOutcome] = field(default_factory=dict, compare=False, repr=False)


def resolve_projection_run(
    engine: Engine,
    settings: Settings,
    *,
    bundle_root: Path,
    declaration_path: Path,
    scorer_id: str | None = None,
    as_of: date,
) -> ProjectionRunContext:
    """Resolve one run's projection configuration, or raise.

    Raises `ProjectionError` / `ProfileBundleError` / `PersonaError` / `TaxonomyError` /
    `EquivalenceError`; a later task maps every one of those to an availability member. Nothing is
    caught here — a preflight that classifies its own failures cannot be reused by a caller that
    wants to classify them differently.

    `scorer_id=None` leaves the choice of entries to the declaration: its `coverage_order` where it
    declares one, `DEFAULT_SCORER_ID` otherwise. Naming a scorer overrides the declaration, so the
    pool then carries no `coverage_order`.

    `scorer_id` is validated first, before anything on disk is read: it is the only input that can
    be judged without touching the bundle, the config dir or the database, and an operator whose
    config names a scorer that does not exist should learn that rather than a bundle diagnosis.

    `engine` is accepted but unused: it is what makes this the run-level twin of
    `posting_context(engine, settings, ...)`, so a caller resolves both halves of a run from one
    `(engine, settings)` pair rather than discovering later that only one of them needed a database.
    """
    overridden = scorer_id is not None
    scorer_id = scorer_id if scorer_id is not None else DEFAULT_SCORER_ID
    scorer = SCORERS.get(scorer_id)
    if scorer is None:
        raise_violation(
            ProjectionIssue.UNKNOWN_SCORER,
            f"no scorer {scorer_id!r}; known: {sorted(SCORERS)}",
            where="run",
        )
    reject_entry_declaring_personas(settings.config_dir)
    taxonomy = load_taxonomy(settings.config_dir)
    table = load_equivalences()
    personas = load_personas(settings.config_dir)
    pool = project_pool(bundle_root, declaration_path, config_dir=settings.config_dir, as_of=as_of)
    if overridden:
        pool = replace(pool, coverage_order=None)
    return ProjectionRunContext(
        pool=pool,
        scorer=scorer,
        scorer_id=scorer_id,
        taxonomy=taxonomy,
        table=table,
        persona_registry_version=personas.version,
        as_of=as_of,
    )


class ProjectionAvailability(StrEnum):
    """Decided ONCE per run. Anything but `AVAILABLE` refuses the whole run before any lead earns
    a ledger disposition, and sets `summary.fatal`.

    Closed. A cause this does not name is a defect here, never a new bucket.
    """

    AVAILABLE = "available"
    MISSING_APPROVAL = "missing_approval"
    STALE_APPROVAL = "stale_approval"
    DECLARATION_MISSING = "declaration_missing"
    DECLARATION_UNREADABLE = "declaration_unreadable"
    DECLARATION_INVALID = "declaration_invalid"
    #: The file `declaration.shell_source` points at (the résumé shell) is broken. Its own member,
    #: never folded into a DECLARATION_* one: those describe `projection.yaml`, this describes a
    #: DIFFERENT file with a different remedy, and an availability member whose whole job is to
    #: name what the operator can act on must not send them to edit the wrong file.
    #: `INVALID` rather than `UNREADABLE` deliberately: the raise site (`load_shell` in
    #: `projection/shell.py`) catches `OSError`, `UnicodeDecodeError`, `yaml.YAMLError`,
    #: `ValidationError` and `ResumeLoadError` in one arm, so the member spans both "cannot be
    #: read" and "read, but not a valid header/education shell".
    SHELL_SOURCE_INVALID = "shell_source_invalid"
    BUNDLE_UNREADABLE = "bundle_unreadable"
    PERSONA_INVALID = "persona_invalid"
    SCORER_INVALID = "scorer_invalid"
    TAXONOMY_INVALID = "taxonomy_invalid"
    EQUIVALENCES_INVALID = "equivalences_invalid"
    TEMPLATE_INVALID = "template_invalid"
    TOOLCHAIN_UNAVAILABLE = "toolchain_unavailable"
    PINNED_BUDGET_OVERFLOW = "pinned_budget_overflow"
    #: The pinned-only résumé would not compile, for a reason that is not a page count and not a
    #: missing binary. Its own member rather than TOOLCHAIN_UNAVAILABLE: that one tells the operator
    #: to install something, and `COMPILE_FAILED` is not evidence the toolchain is absent — it is
    #: evidence that a compile which RAN did not produce a readable PDF. The cause is genuinely
    #: ambiguous (see `select._fatal_if_infrastructure`), so the member names the observation, and
    #: the remedy it points at is the compile log rather than a package manager.
    PINNED_SET_UNRENDERABLE = "pinned_set_unrenderable"


class ProjectionLeadOutcome(StrEnum):
    """One per lead the projection stage was RESPONSIBLE for, reachable only once availability is
    `AVAILABLE`. Skipping one lead leaves the run running, so no member here may name a
    run-invariant *cause*: the page budget is one global profile column and the pinned set is fixed
    by the frozen declaration, so a lead can never be the unit at which either is decided.

    "Responsible for" rather than "attempted", because of `NOT_ATTEMPTED` below — the one member
    that names an absence of attempt rather than an outcome of one. The stage's balance is over the
    leads it was handed, so a lead it never reached still has to appear somewhere in it.

    Closed. A cause this does not name is a defect here, never a new bucket.
    """

    PROJECTED = "projected"
    POSTING_UNAVAILABLE = "posting_unavailable"
    EXTRACTION_UNAVAILABLE = "extraction_unavailable"
    #: Adding one CANDIDATE entry made the compile fail when the same document without it compiled.
    #: Named for the observation, not a cause: `COMPILE_FAILED` cannot tell content from environment
    #: (`select._fatal_if_infrastructure`), so what this member claims is ATTRIBUTION — that entry
    #: is what changed. Per-lead, and not a contradiction of the run-invariance rule above: which
    #: candidates are compiled at all is decided per posting by `select`, so this is not the same
    #: claim as "the pinned set" or "the page budget", both fixed before any JD is read.
    CANDIDATE_UNRENDERABLE = "candidate_unrenderable"
    LINEAGE_MISMATCH = "lineage_mismatch"
    OUTPUT_IO_FAILURE = "output_io_failure"
    #: The stage was aborted by a RUN-scoped cause before this lead was projected — the lead it
    #: aborted on, and every lead behind it. Not a diagnosis and not this lead's fault: the typed
    #: cause is `summary.projection_availability`, and `fatal` says it once for the whole run.
    #:
    #: It exists because a run-scoped cause can surface *inside* the per-lead loop — `select()`
    #: raises three of them, and `compile_prefix` can raise `TemplateArtifactError` — and without a
    #: terminal bucket those leads are counted nowhere while the funnel stage still declares it
    #: entered at the full shortlist. That is a stage that DOES NOT RECONCILE, and it was a fourth
    #: case outside the three the design promises are exhaustive (flag absent / preflight refused /
    #: balanced run). A bucket that closes the balance is the smaller claim; the alternative
    #: considered and rejected was hoisting the pinned-set compile to the preflight, which cannot
    #: cover an environment that dies mid-run and would delete `_fatal_if_infrastructure`'s
    #: escalation path (`select.py`).
    #:
    #: Not run-invariant *as a cause* — it names no cause at all — so it does not contradict the
    #: rule above. And it earns no ledger disposition: `_record_shortlist_dispositions` runs with
    #: `stage_completed=False` on any fatal path, so these leads stay reachable tomorrow.
    NOT_ATTEMPTED = "not_attempted"


#: One row per `ProjectionIssue` member, in the order `errors.py` declares them. The table is the
#: deliverable: totality asserted without a readable table is unreviewable, and a member's scope
#: is a judgement that has to be written down where the next reader can disagree with it.
#:
#: A read-only proxy, not a bare `dict`: the `Mapping` annotation closes the table for mypy only,
#: and "a cause this does not name is a defect here, never a new bucket" has to hold for a caller
#: holding the object at runtime too. `MappingProxyType` makes `ISSUE_SCOPE[x] = y` a `TypeError`.
ISSUE_SCOPE: Mapping[ProjectionIssue, ProjectionAvailability | ProjectionLeadOutcome]
ISSUE_SCOPE = MappingProxyType({
    # -- declaration: read once per run out of `config_dir`, so every arm is run-scoped ---
    ProjectionIssue.DECLARATION_UNREADABLE: ProjectionAvailability.DECLARATION_UNREADABLE,
    ProjectionIssue.DECLARATION_MISSING: ProjectionAvailability.DECLARATION_MISSING,
    ProjectionIssue.MALFORMED_DECLARATION: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.UNKNOWN_ENTRY_KIND: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.DUPLICATE_ENTITY_ID: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.DUPLICATE_BULLET_PREDICATE: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.UNRESOLVED_PLACEHOLDER: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.MALFORMED_PLACEHOLDER: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.MISSING_OPEN_RANGE_LABEL: ProjectionAvailability.DECLARATION_INVALID,
    # -- fallback: `no_match_fallback_ids` is declaration content, validated with it ------
    ProjectionIssue.FALLBACK_ID_NOT_A_CANDIDATE: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FALLBACK_ID_DUPLICATED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FALLBACK_OVERLAPS_PINNED: ProjectionAvailability.DECLARATION_INVALID,
    # -- bundle -------------------------------------------------------------------------
    ProjectionIssue.BUNDLE_UNREADABLE: ProjectionAvailability.BUNDLE_UNREADABLE,
    # -- bundle references: the fidelity contract. Every arm is the declaration asking the
    # bundle for something the bundle will not give it, resolved once when the pool is
    # projected — identical for every posting, so DECLARATION_INVALID and not a lead skip.
    ProjectionIssue.UNKNOWN_BUNDLE_ID: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FACT_NOT_RESUME_SURFACED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FACT_NOT_EFFECTIVE: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FACT_EXPIRED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.FACT_VALUE_KIND_NOT_ADMITTED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.CLAIM_NOT_APPROVED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.CLAIM_NOT_RESUME_SURFACED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.CLAIM_SUBJECT_MISMATCH: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.SKILL_NOT_RESUME_SURFACED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.BULLET_TEXT_ALTERED: ProjectionAvailability.DECLARATION_INVALID,
    ProjectionIssue.BULLET_PREDICATE_NO_FACTS: ProjectionAvailability.DECLARATION_INVALID,
    # -- shell: the file `declaration.shell_source` names — a DIFFERENT file from the
    # declaration, with a different remedy, so it gets its own member rather than a
    # DECLARATION_* one. `load_shell` (`shell.py:55-71`) catches OSError, UnicodeDecodeError,
    # yaml.YAMLError, ValidationError and ResumeLoadError in one arm, which is why the member is
    # named INVALID: it spans "cannot be read" and "read, but not a valid shell".
    ProjectionIssue.SHELL_SOURCE_UNREADABLE: ProjectionAvailability.SHELL_SOURCE_INVALID,
    # -- persona: the registry is loaded once per run ------------------------------------
    ProjectionIssue.PERSONA_DECLARES_ENTRIES: ProjectionAvailability.PERSONA_INVALID,
    # -- owner gate: one stamp per (declaration, bundle) pair, not per posting -----------
    ProjectionIssue.MISSING_PROJECTION_APPROVAL: ProjectionAvailability.MISSING_APPROVAL,
    ProjectionIssue.STALE_PROJECTION_APPROVAL: ProjectionAvailability.STALE_APPROVAL,
    # -- selection: raised from `select()` DURING a lead, and still run-scoped -----------
    #: The pinned set comes from the frozen declaration and the budget from one global profile
    #: column, so if the pinned entries alone overflow for one posting they overflow for all.
    #: Per-lead, this would skip every lead in turn and report N content failures for one
    #: setting; run-scoped, it names `resume_max_pages` once.
    ProjectionIssue.PINNED_SET_EXCEEDS_BUDGET: ProjectionAvailability.PINNED_BUDGET_OVERFLOW,
    #: A missing `tectonic`/`pdfinfo` or an unclassified gate reason is a property of the
    #: machine, identical for every posting. Per-lead, it would re-shell out to an absent
    #: binary once per lead and bill each failure to the owner's content. `BINARY_MISSING` is typed
    #: separately from `COMPILE_FAILED` by `evaluate_compile`, so this really is the machine; a
    #: non-zero tectonic EXIT is not in here — see the two rows below.
    ProjectionIssue.COMPILE_INFRASTRUCTURE_FAILURE: ProjectionAvailability.TOOLCHAIN_UNAVAILABLE,
    #: PER-LEAD, justified by ATTRIBUTION and not by cause. The same document minus this candidate
    #: compiled `OK` moments earlier, so this entry is what changed. Run-scoped, this reported
    #: "toolchain unavailable" for a working tectonic and aborted every remaining lead.
    #:
    #: Two honest limits. (1) The candidate set is JD-DEPENDENT, so the same bad entry skips only
    #: the leads whose JD admits it, and a lead whose JD never admits entry X is unaffected by X
    #: being broken. That is correct rather than a gap — the entry is genuinely absent from those
    #: leads' résumés — but it means this outcome's count is a count of AFFECTED leads, not of
    #: broken entries: one bad character shows up as anywhere from 0 to N skips. (2) Attribution is
    #: not proof of cause. An environment that died between the two compiles lands here once; the
    #: NEXT lead's pinned-only compile then fails unattributably and takes the run-scoped row below,
    #: so a real outage costs one misattributed lead and then stops the run, never a silent empty
    #: day.
    ProjectionIssue.CANDIDATE_COMPILE_FAILED: ProjectionLeadOutcome.CANDIDATE_UNRENDERABLE,
    #: RUN-SCOPED. `COMPILE_FAILED` on the pinned-only prefix: nothing smaller has compiled, so
    #: nothing is attributable, and the pinned set is fixed by the frozen declaration — so it is
    #: run-invariant by exactly the `PINNED_SET_EXCEEDS_BUDGET` argument above. Fatal is right for
    #: both readings of an ambiguous failure: a systemic outage must be fatal, and an authoring bug
    #: would otherwise skip every lead in turn and report N content failures for one broken bullet.
    #: NOT folded into TOOLCHAIN_UNAVAILABLE — see `ProjectionAvailability.PINNED_SET_UNRENDERABLE`.
    ProjectionIssue.PINNED_SET_COMPILE_FAILED: ProjectionAvailability.PINNED_SET_UNRENDERABLE,
    #: PER-LEAD, deliberately. `posting_context` raises this when the taxonomy extraction backing
    #: `jd_skills_for` is missing for THIS posting at the run's taxonomy version. One way to
    #: reach it is a mid-run edit to `taxonomy.yaml`: `run_preflight` still loads its own
    #: taxonomy on every `posting_context` call, so a later lead can backfill against a version
    #: the run is not holding. That is acceptable precisely BECAUSE this row is per-lead — the
    #: lead is skipped and counted, and no résumé is ever rendered under two taxonomies. It is
    #: not run-scoped: an extraction row is posting-specific, so refusing the whole run for one
    #: posting's missing row would drop every other lead for an unrelated reason.
    ProjectionIssue.NO_JD_EXTRACTION: ProjectionLeadOutcome.EXTRACTION_UNAVAILABLE,
    # -- output --------------------------------------------------------------------------
    #: PER-LEAD, by attribution rather than by cause. `_publish` writes exactly one lead's two
    #: sidecars, so a failure there is observably about that lead's output directory.
    #: A full disk is run-invariant and will be counted once per lead, which is the same limit
    #: `CANDIDATE_COMPILE_FAILED` accepts and for the same reason: nothing typed distinguishes
    #: `ENOSPC` from one unwritable path, and refusing the whole run for a single bad directory
    #: would drop every other lead for an unrelated reason.
    ProjectionIssue.OUTPUT_IO_FAILURE: ProjectionLeadOutcome.OUTPUT_IO_FAILURE,
    # -- posting: per-lead by construction; another posting is unaffected ----------------
    ProjectionIssue.POSTING_NOT_OPEN: ProjectionLeadOutcome.POSTING_UNAVAILABLE,
    ProjectionIssue.POSTING_NO_CURRENT_VERSION: ProjectionLeadOutcome.POSTING_UNAVAILABLE,
    # -- run configuration ---------------------------------------------------------------
    ProjectionIssue.UNKNOWN_SCORER: ProjectionAvailability.SCORER_INVALID,
})

#: The run-scoped causes that arrive as a FOREIGN exception rather than a `ProjectionIssue`,
#: matched by type in order (each entry is checked with `isinstance`, so a subclass of
#: `ProfileBundleError` resolves to the same arm as its base). Ordered most specific first.
FOREIGN_AVAILABILITY: tuple[tuple[type[Exception], ProjectionAvailability], ...] = (
    # Run-invariant: one template per run, resolved from `config_dir` or the bundled default.
    (TemplateArtifactError, ProjectionAvailability.TEMPLATE_INVALID),
    # Run-invariant: `load_taxonomy` / `load_equivalences` are called once by
    # `resolve_projection_run`, and both raise `ValueError` subclasses that are disjoint.
    (TaxonomyError, ProjectionAvailability.TAXONOMY_INVALID),
    (EquivalenceError, ProjectionAvailability.EQUIVALENCES_INVALID),
    (PersonaError, ProjectionAvailability.PERSONA_INVALID),
    # `project_pool` calls `read_stamp`, which raises `ProfileBundleError` (not
    # `ProjectionError`) for a stamp this build cannot parse — so this family really does
    # escape `resolve_projection_run` and must map.
    (ProfileBundleError, ProjectionAvailability.BUNDLE_UNREADABLE),
)


def classify_availability(exc: Exception) -> ProjectionAvailability:
    """The run-scoped catalog member `exc` means, or an `AssertionError`.

    Never returns a default: an unmapped exception at a run gate would otherwise become a silent
    new bucket, and the whole point of a closed catalog is that it cannot grow by accident.
    A `ProjectionError` carrying a PER-LEAD issue is equally a defect here — it means a lead
    failure reached a run gate — so it raises rather than being promoted to fatal.

    Every guard is an explicit `raise AssertionError`, never a bare `assert`: `-O` strips asserts,
    and a stripped scope guard here does not fall through to the terminal raise — it RETURNS
    `ISSUE_SCOPE[issue]`, i.e. a `ProjectionLeadOutcome` typed as a `ProjectionAvailability` — the
    silent wrong bucket two catalogs exist to prevent, so it may not depend on an interpreter flag.
    `AssertionError` is kept as the type (rather than a `ProjectionIssue`) because these are defects
    in this table, not refusals of the owner's projection.
    """
    if isinstance(exc, ProjectionError):
        issue = exc.violation.issue
        scope = ISSUE_SCOPE.get(issue)
        if scope is None:
            raise AssertionError(f"unmapped ProjectionIssue {issue!r}")
        if not isinstance(scope, ProjectionAvailability):
            raise AssertionError(
                f"{issue!r} is a per-lead outcome ({scope!r}), not a run-scoped availability"
            )
        return scope
    for family, availability in FOREIGN_AVAILABILITY:
        if isinstance(exc, family):
            return availability
    raise AssertionError(f"unclassified projection failure {type(exc).__name__}: {exc}")


def classify_lead_outcome(exc: Exception) -> ProjectionLeadOutcome:
    """The per-lead catalog member `exc` means, or an `AssertionError`.

    Refuses a run-scoped cause: those surface inside the per-lead loop too (`select()` raises
    `PINNED_SET_EXCEEDS_BUDGET` and `COMPILE_INFRASTRUCTURE_FAILURE` while building one lead), and
    a caller that fed one here would grant the remaining leads a disposition under a run-wide
    fault. The caller reads `ISSUE_SCOPE` / `FOREIGN_AVAILABILITY` to route by scope first.

    Explicit raises, never bare `assert`, for the same reason as `classify_availability`: under `-O`
    the stripped scope guard returned a `ProjectionAvailability` typed as a `ProjectionLeadOutcome`,
    and the stripped type guard reached `exc.violation` on a foreign exception and leaked an
    `AttributeError` in place of this function's own refusal.
    """
    if not isinstance(exc, ProjectionError):
        raise AssertionError(f"unclassified lead failure {type(exc).__name__}: {exc}")
    issue = exc.violation.issue
    scope = ISSUE_SCOPE.get(issue)
    if scope is None:
        raise AssertionError(f"unmapped ProjectionIssue {issue!r}")
    if not isinstance(scope, ProjectionLeadOutcome):
        raise AssertionError(
            f"{issue!r} is a run-scoped availability ({scope!r}), not a per-lead outcome"
        )
    return scope


@dataclass(frozen=True)
class ProjectionResult:
    """One lead's projection. `outcome` is `PROJECTED` and every other field is set on the only
    path that returns — every refusal raises instead, so the caller classifies it through
    `classify_lead_outcome` / `ISSUE_SCOPE` rather than reading a sentinel out of this.

    Every field is therefore NON-OPTIONAL. They were `| None` on the theory that a caller holding a
    result for a skipped lead would want somewhere to put it; no such caller exists or can exist,
    because a skipped lead never gets a `ProjectionResult` at all — it gets an exception. An
    optional field that cannot be `None` buys nothing and costs every reader a dead null check
    (`cli/projection_cmd.py` had written one as an `assert`), which is exactly the check a reader
    then wonders how to reach.
    """

    outcome: ProjectionLeadOutcome
    resume_path: Path
    manifest_path: Path
    lineage: ResumeSourceLineage
    selection: SelectionResult


def _publish(out_dir: Path, files: Mapping[str, bytes]) -> None:
    """Put `files` into `out_dir`, staged in a sibling temp directory and renamed in only once
    every byte exists.

    A husk — an output directory holding one sidecar and no résumé — is precisely what the
    pipeline's cleanup cannot undo: `_remove_if_empty` (`pipeline/runner.py`) calls `rmdir()`,
    which refuses a non-empty directory, and `tests/pipeline/test_pipeline_run.py` pins that a
    failed lead leaves nothing behind. So `out_dir` is not created at all until both payloads are
    on disk under a name nothing else knows.

    Staging is a SIBLING of `out_dir`, never `$TMPDIR`: `os.replace` across filesystems fails with
    `EXDEV`, and a temp dir and a data dir routinely live on different ones.
    """
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    # `mkdtemp` creates the directory 0700, so on the fresh-directory path below `out_dir` lands
    # more restrictive than `mkdir` would have made it. Deliberate: it holds the owner's résumé.
    staging = Path(tempfile.mkdtemp(prefix=".projection-", dir=out_dir.parent))
    try:
        for name, payload in files.items():
            (staging / name).write_bytes(payload)
        if out_dir.exists():
            # A directory that already exists — a re-run over a day's output, or a caller that
            # created it. The pipeline is NOT such a caller: its per-lead loop deliberately leaves
            # `dest` uncreated so a refusing lead leaves no husk (`runner.py`), so this branch is
            # reached by a second projection of the same lead, never by the first.
            #
            # `os.replace` will not rename onto a non-empty directory, so each file is published
            # individually — and that means the operation is NOT pair-atomic here: an `OSError` on
            # the second `os.replace` leaves the first file already swapped for its new version
            # beside the previous run's copy of the second. What cannot happen is a partially
            # WRITTEN file: both payloads are fully materialised in `staging` before either
            # `os.replace` runs. The fresh-directory branch below is atomic in both senses.
            for name in files:
                os.replace(staging / name, out_dir / name)
        else:
            os.replace(staging, out_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def project_for_posting(
    ctx: ProjectionRunContext,
    engine: Engine,
    settings: Settings,
    posting_id: int,
    *,
    out_dir: Path,
    compile_runner: CompileRunner,
) -> ProjectionResult:
    """Project one lead: Stage 2 selection against `posting_id`, then both sidecars into `out_dir`.

    **Never calls `project_pool`.** The pool, the scorer, the taxonomy, the equivalence table and
    `as_of` all come from `ctx`, resolved once per run by `resolve_projection_run`. A per-lead
    re-resolve would let lead 2 be built under rules lead 1 was not built under, which no digest
    over the pool or hash over the résumé bytes can detect.

    Nothing is classified: `posting_context` and `select` raise `ProjectionError`, and `select`'s
    `compile_prefix` can raise `TemplateArtifactError` from `LatexRenderer.emit` when the owner
    supplied a custom template with a leftover artifact in it. A caller routes each by scope
    (`ISSUE_SCOPE` first, then `classify_lead_outcome`); classifying here would fix one caller's
    policy for both. The one exception that IS caught is the `OSError` from publishing the two
    sidecars, re-raised as `OUTPUT_IO_FAILURE` — that is a translation into this package's own
    catalog at the raise site, not a classification: it still leaves the scope routing to the
    caller, and without it the loop's only route for a write failure was an aborted run.

    The compiles inside `select` are scratch, discarded with the temp directory they wrote into:
    they exist only to measure page count against the budget. `tailor run` renders the artifact
    the owner actually sends.
    """
    posting = posting_context(engine, settings, posting_id, taxonomy=ctx.taxonomy)
    renderer = LatexRenderer(config_dir=settings.config_dir)

    with tempfile.TemporaryDirectory(prefix="boardwatch-projection-select-") as scratch:
        scratch_dir = Path(scratch)

        def compile_prefix(resume: Resume) -> GateResult:
            source = renderer.emit(resume)
            outcome = ctx.previews.get(source)
            if outcome is None:
                outcome = renderer.to_pdf(source, scratch_dir, "select-preview", compile_runner)
                # Only a measured page count is kept: a failed compile may pass the next time.
                if outcome.reason is CompileReason.OK:
                    ctx.previews[source] = outcome
            return evaluate_compile(outcome, max_pages=posting.page_budget)

        selection = select(
            ctx.pool,
            posting,
            ctx.scorer,
            table=ctx.table,
            taxonomy=ctx.taxonomy,
            compile_prefix=compile_prefix,
        )

    # The one `bytes` object. Both hashes are taken from it and from the model that produced it —
    # never by re-reading `resume_path`, which would leave a read/swap/read window in which the
    # hashed bytes and the parsed document are not the same file.
    document = resume_document_bytes(selection.resume)
    resume_sha256 = hashlib.sha256(document).hexdigest()
    # `resume_document_bytes`' own contract is `load_resume(path) == resume`
    # (tests/projection/test_projection_serialize.py), so hashing the in-memory model here yields
    # exactly what a reader who loads `document` back and hashes the model will compute.
    resume_model_sha256 = hashlib.sha256(
        selection.resume.model_dump_json().encode("utf-8")
    ).hexdigest()

    # Every candidate's score, not just the admitted ones — the manifest's own job is to record
    # "which score each candidate got" (manifest.py's docstring), including one that never
    # cleared `ADMISSION_FLOOR`.
    entries_by_id = {entry.entry_id: entry for entry in ctx.pool.resume.entries}
    jd_skills_set = set(posting.jd_skills)
    # Under `coverage_order` an entry has no fixed score, so what is recorded is how many job skills
    # it shows by itself: the input the choice was made from.
    scorer_id = COVERAGE_ORDER_ID if selection.by_coverage else ctx.scorer_id

    def score(entry: Entry) -> Decimal:
        if selection.by_coverage:
            return Decimal(len(shown_skills(entry, jd_skills_set, ctx.table, ctx.taxonomy)))
        return ctx.scorer(entry, jd_skills_set, ctx.table, ctx.taxonomy)

    scores = tuple(
        (entry_id, str(score(entries_by_id[entry_id])))
        for entry_id in ctx.pool.candidate_entry_ids
    )
    # Each bullet's source id IS its `bullet_id`: `pool._build_entry` sets `bullet_id=claim_id` for
    # a `claims`-derived bullet and `bullet_id=fact.fact_id` for a `bullet_predicates`-derived one
    # (D-188), so the mapping is read from the rendered bullets rather than re-derived from the
    # declaration's `claims` — a `bullet_predicates` entry declares no per-bullet id there. Scoped
    # to `selection.resume.entries` (the FINAL résumé), so a dropped candidate's bullets are absent.
    claim_to_bullet = tuple(
        (bullet.bullet_id, bullet.bullet_id)
        for entry in selection.resume.entries
        for bullet in entry.bullets
    )
    manifest = ProjectionManifest(
        manifest_schema=MANIFEST_SCHEMA_VERSION,
        bundle_revision=ctx.pool.bundle_revision,
        bundle_digest=ctx.pool.bundle_digest,
        projection_digest=ctx.pool.projection_digest,
        posting_id=posting.posting_id,
        jd_skills=tuple(sorted(posting.jd_skills)),
        pinned_entry_ids=selection.pinned_entry_ids,
        selected_entry_ids=tuple(e.entry_id for e in selection.resume.entries),
        scores=scores,
        claim_to_bullet=claim_to_bullet,
        posting_version_id=posting.posting_version_id,
        as_of=ctx.as_of.isoformat(),
        scorer_id=scorer_id,
        taxonomy_version=ctx.taxonomy.version,
        equivalence_version=ctx.table.version,
        persona_registry_version=ctx.persona_registry_version,
        resume_sha256=resume_sha256,
        resume_model_sha256=resume_model_sha256,
    )
    lineage = ResumeSourceLineage(
        kind="projection",
        bundle_revision=ctx.pool.bundle_revision,
        bundle_digest=ctx.pool.bundle_digest,
        projection_digest=ctx.pool.projection_digest,
        posting_version_id=posting.posting_version_id,
        as_of=ctx.as_of.isoformat(),
        scorer_id=scorer_id,
        taxonomy_version=ctx.taxonomy.version,
        equivalence_version=ctx.table.version,
        persona_registry_version=ctx.persona_registry_version,
        resume_sha256=resume_sha256,
        resume_model_sha256=resume_model_sha256,
        manifest_schema=MANIFEST_SCHEMA_VERSION,
    )
    try:
        _publish(
            out_dir,
            {RESUME_FILENAME: document, MANIFEST_FILENAME: manifest_bytes(manifest)},
        )
    except OSError:
        # Typed at the raise site, so the pipeline's per-lead loop routes it through the closed
        # catalog like every other refusal. Left as a bare `OSError`, it reached the loop as a
        # foreign exception, and a foreign exception there is (correctly) not a lead outcome — a
        # full disk would have aborted the run through `classify_availability`'s refusal rather
        # than skipping the lead it actually happened to. The caught exception stays as this
        # error's `__context__`, so the errno and the path it names are still in the traceback;
        # neither is interpolated into the message, which several boundaries copy into a report.
        raise_violation(
            ProjectionIssue.OUTPUT_IO_FAILURE,
            f"the projected résumé and manifest for posting {posting.posting_id} could not be "
            f"written into {out_dir.name}",
            where=f"posting:{posting.posting_id}",
        )
    return ProjectionResult(
        outcome=ProjectionLeadOutcome.PROJECTED,
        resume_path=out_dir / RESUME_FILENAME,
        manifest_path=out_dir / MANIFEST_FILENAME,
        lineage=lineage,
        selection=selection,
    )


__all__ = [
    "FOREIGN_AVAILABILITY",
    "ISSUE_SCOPE",
    "MANIFEST_FILENAME",
    "ProjectionAvailability",
    "ProjectionLeadOutcome",
    "ProjectionResult",
    "ProjectionRunContext",
    "RESUME_FILENAME",
    "classify_availability",
    "classify_lead_outcome",
    "project_for_posting",
    "resolve_projection_run",
]
