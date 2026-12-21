"""boardwatch eligibility facts|policy (§4.6, D-P2-1, D-P2-4).

User controls land BEFORE any automatic evaluation, so this CLI is the only writer of the
eligibility facts and severity policy. Every value is validated against the CATALOG's
declared choices, never against a literal spelled here: the vocabulary in an error message
comes from the catalog, so it stays correct as the catalog grows (D-P2-4).

No module-level string collection lives here. This module is scoped under R9, which flags a
non-empty string collection at a declaration position with no allowlist, so the severity set
is read from the Policy type and any small word lists stay inside function bodies.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from typing import Any, NoReturn, get_args

import typer
from rich.console import Console
from rich.table import Table

from boardwatch.cli._profile_row import (
    engine_facts_of,
    facts_of,
    policy_of,
    refuse_unusable_profile_row,
)
from boardwatch.cli.context import build_context
from boardwatch.core.settings import Settings, load_settings
from boardwatch.eligibility.catalog import FamilySpec, FieldSpec, RulesCatalog, load_rules
from boardwatch.eligibility.engine import not_applicable_field_families
from boardwatch.eligibility.extract_llm import extract_and_record
from boardwatch.eligibility.facts import (
    Facts,
    Policy,
    PolicyChoice,
    ProfileRowInvalid,
    facts_payload,
    parse_facts,
)
from boardwatch.eligibility.gate_handshake import apply_gate_verdicts, build_gate_request
from boardwatch.eligibility.oracle import (
    OracleVerdict,
    apply_oracle_verdicts,
    build_label_request,
    read_worksheet,
)
from boardwatch.eligibility.preflight import current_identity, run_eligibility
from boardwatch.eligibility.read import current_evaluations_chunked
from boardwatch.eligibility.scoring import SHIP_AUDIT_COVERAGE_BAR, load_labeled_set, score
from boardwatch.llm.cache import ResponseCache
from boardwatch.llm.client import LaneDeathReason, LLMLaneDeadError
from boardwatch.llm.factory import build_client
from boardwatch.llm.payload import preview_text
from boardwatch.notify.delivery_drought import window_run_ids
from boardwatch.pipeline.runner import DEFAULT_TOP_N
from boardwatch.rank.role_taxonomy import ROLE_TAXONOMY_FILE
from boardwatch.reports.abstain import build_abstain_report
from boardwatch.reports.leveling_bindings import DEFAULT_MIN_N, LevelingReportError, leveling_report
from boardwatch.scan.coordinator import ScanLockHeldError, scan_lease
from boardwatch.store.abstain_queries import count_requirement_dispositions
from boardwatch.store.db import ensure_schema, get_engine, get_readonly_engine
from boardwatch.store.eligibility_archive import (
    ArchiveIdentityChanged,
    ArchiveIdReuse,
    ArchiveMismatch,
    ArchivePlan,
    ArchiveTriggerMissing,
    archive_path,
    archive_superseded,
    plan_archive,
)
from boardwatch.store.queries import (
    RUN_FAILED,
    RUN_OK,
    current_posting_versions,
    ensure_run,
    finish_run,
    get_profile,
    save_eligibility,
)

console = Console()

eligibility_app = typer.Typer(no_args_is_help=True, help="Eligibility facts and severity policy.")
facts_app = typer.Typer(invoke_without_command=True, help="Show or set your eligibility facts.")
policy_app = typer.Typer(invoke_without_command=True, help="Show or set severity per family.")
label_app = typer.Typer(
    no_args_is_help=True, help="Oracle-judge labeling handshake: request/apply."
)
gate_app = typer.Typer(
    no_args_is_help=True,
    help="Final eligibility gate handshake over the ranked shortlist: request/apply.",
)
eligibility_app.add_typer(facts_app, name="facts")
eligibility_app.add_typer(policy_app, name="policy")
eligibility_app.add_typer(label_app, name="label")
eligibility_app.add_typer(gate_app, name="gate")

# Worksheet default: the labeled-set *.jsonl directory the label/score commands read and
# write. Rooted under the user's own data_dir (not a repo-relative path) so multi-tenancy
# holds — the owner's worksheet lives in a gitignored working dir and is passed via
# --worksheet, never hardcoded here.
_DEFAULT_WORKSHEET_DIRNAME = "eligibility-labels"


def _no_profile() -> NoReturn:
    console.print("no profile yet, run `boardwatch init` first")
    raise typer.Exit(code=1)


def _coerce(field: FieldSpec, value: str) -> object:
    """A source-form value validated against one catalog field's declared type and choices.

    Every rejection raises typer.BadParameter carrying the declared choices, so the message
    vocabulary comes from the catalog and never from a literal here.
    """
    if field.type == "choice":
        if value not in field.choices:
            raise typer.BadParameter(
                f"{value!r} is not a valid {field.name}. Choices: {', '.join(field.choices)}"
            )
        return value
    if field.type == "choice_set":
        items = [item.strip() for item in value.split(",") if item.strip()]
        for item in items:
            if item not in field.choices:
                raise typer.BadParameter(
                    f"{item!r} is not a valid {field.name}. "
                    f"Choices: {', '.join(field.choices)}"
                )
        return tuple(sorted(set(items)))
    if field.type == "int":
        # str.isdigit() is True for Unicode digits like "²" that int() cannot parse, so guard
        # with isascii() too: the point is a clean BadParameter, never a raw ValueError.
        if not (value.isascii() and value.isdigit()):
            raise typer.BadParameter(f"{field.name} must be a whole number, got {value!r}")
        return int(value)
    if field.type == "bool":
        truthy = {"true", "yes", "y", "1", "on"}
        falsy = {"false", "no", "n", "0", "off"}
        low = value.strip().lower()
        if low in truthy:
            return True
        if low in falsy:
            return False
        raise typer.BadParameter(f"{field.name} must be yes or no, got {value!r}")
    raise typer.BadParameter(f"unsupported field type {field.type!r}")


def _resolve_field(family: FamilySpec, fact_name: str, field_name: str) -> FieldSpec:
    if family.answer_type == "structured":
        field_names = ", ".join(spec.name for spec in family.fields)
        if not field_name:
            raise typer.BadParameter(
                f"{fact_name} is structured, so set it as {fact_name}.<field> "
                f"where <field> is one of: {field_names}"
            )
        field = next((spec for spec in family.fields if spec.name == field_name), None)
        if field is None:
            raise typer.BadParameter(
                f"unknown field {field_name!r} for {fact_name}. Fields: {field_names}"
            )
        return field
    if field_name:
        raise typer.BadParameter(f"{fact_name} is a scalar fact and takes no field")
    return family.fields[0]


def _refuse_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """`json.loads` keeps the last of two equal keys, which would drop a declaration unseen."""
    seen: dict[str, object] = {}
    for key, item in pairs:
        if key in seen:
            raise typer.BadParameter(f"duplicate key {key!r} in the licence inventory")
        seen[key] = item
    return seen


def set_fact(facts: Facts, catalog: RulesCatalog, dotted: str, value: str) -> Facts:
    """Apply one dotted assignment to the facts, returning a new Facts.

    `dotted` is `<fact>` for a scalar family or `<fact>.<field>` for a structured one. The
    fact is looked up by iterating the catalog for a matching `family.fact`, and the value is
    validated against the matching field's declared type and choices. Pure and CLI-free.
    """
    if dotted == "professional_licences":
        # Replace the entire declaration atomically, including its completeness flag.
        try:
            inventory = json.loads(value, object_pairs_hook=_refuse_duplicate_keys)
            return parse_facts({**facts.model_dump(), dotted: inventory})
        except json.JSONDecodeError as exc:
            raise typer.BadParameter("expected a JSON licence inventory or null") from exc
        except ProfileRowInvalid as exc:
            raise typer.BadParameter(exc.reason) from exc
    fact_name, _, field_name = dotted.partition(".")
    family = next(
        (candidate for candidate in catalog.families if candidate.fact == fact_name), None
    )
    if family is None:
        names = {candidate.fact for candidate in catalog.families}
        valid = ", ".join(sorted(names | {"professional_licences"}))
        raise typer.BadParameter(f"unknown fact {fact_name!r}. Valid facts: {valid}")
    field = _resolve_field(family, fact_name, field_name)
    parsed = _coerce(field, value)
    data = facts.model_dump()
    if family.answer_type == "structured":
        sub = dict(data.get(fact_name) or {})
        sub[field.name] = parsed
        data[fact_name] = sub
    else:
        data[fact_name] = parsed
    return Facts.model_validate(data)


def set_field_of_study(facts: Facts, catalog: RulesCatalog, value: str) -> Facts:
    """Set the profile's field_of_study, validated against the catalog's closed vocabulary.

    A non-family scalar: set_fact resolves a `family.fact`, and the degree family's fact is
    `highest_degree`. Pure and CLI-free apart
    from the BadParameter it raises for a friendly message.
    """
    declared = sorted(spec.id for spec in catalog.fields_of_study)
    if value not in declared:
        valid = ", ".join(declared) or "(none declared)"
        raise typer.BadParameter(f"unknown field_of_study {value!r}. Valid: {valid}")
    return facts.model_copy(update={"field_of_study": value})


def set_policy(policy: Policy, catalog: RulesCatalog, family_id: str, choice: str) -> Policy:
    """Apply one family severity to the policy, returning a new Policy. Pure and CLI-free.

    The family must be a catalog family id and the choice a declared severity; both rejections
    raise typer.BadParameter carrying the valid vocabulary, which comes from the catalog and the
    Policy type, never a literal spelled at a call site."""
    valid_families = [spec.id for spec in catalog.families]
    if family_id not in valid_families:
        raise typer.BadParameter(
            f"unknown policy family {family_id!r}. Valid families: {', '.join(valid_families)}"
        )
    severities = get_args(PolicyChoice)
    if choice not in severities:
        raise typer.BadParameter(f"unknown severity {choice!r}. Valid: {', '.join(severities)}")
    return policy.model_copy(update={"families": {**policy.families, family_id: choice}})


def set_ceiling(policy: Policy, catalog: RulesCatalog, family_id: str, years: int) -> Policy:
    """Apply one family's near-miss ceiling, returning a new Policy. Pure and CLI-free.

    The family must be one the catalog declares a band on. That is a NARROWER test than
    `set_policy`'s: `work_auth` is a real family and would pass a family-id check, but it
    declares no band, so a ceiling on it is inert — it would be stored, hashed, and would
    re-key the ledger while changing no verdict. Refuse it and name the families where a
    ceiling means something, which comes from the catalog and is never a literal here.
    """
    declared = sorted(
        family.id for family in catalog.families if family.near_miss_years_ceiling > 0
    )
    if family_id not in declared:
        raise typer.BadParameter(
            f"family {family_id!r} declares no near-miss band, so a ceiling on it would "
            f"change no verdict. Families with one: {', '.join(declared) or '(none)'}"
        )
    if years < 0:
        raise typer.BadParameter(f"ceiling must be 0 or more, got {years}")
    return policy.model_copy(
        update={
            "near_miss_years_ceilings": {**policy.near_miss_years_ceilings, family_id: years}
        }
    )


def _render_value(value: object) -> str:
    if value is None:
        return "not set"
    if isinstance(value, tuple):
        return ", ".join(value) if value else "not set"
    return str(value)


@facts_app.callback(invoke_without_command=True)
def facts_root(ctx: typer.Context) -> None:
    """Show every declared fact and its current value."""
    if ctx.invoked_subcommand is not None:
        return
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.connect() as conn:
        row = get_profile(conn)
    if row is None:
        _no_profile()
    facts = engine_facts_of(row.eligibility_facts_json, app_ctx.settings.config_dir)
    for family in catalog.families:
        if family.answer_type == "structured":
            sub = getattr(facts, family.fact)
            console.print(f"{family.label}:")
            for field in family.fields:
                value = getattr(sub, field.name) if sub is not None else None
                console.print(f"  {field.name}: {_render_value(value)}")
        else:
            console.print(f"{family.label}: {_render_value(getattr(facts, family.fact))}")
    console.print(
        f"Career field: {_render_value(facts.career_field)} (from {ROLE_TAXONOMY_FILE})"
    )
    console.print(f"Field of study: {_render_value(facts.field_of_study)}")
    inventory = facts.professional_licences
    if inventory is not None:
        typer.echo(f"Professional licences: {inventory.model_dump_json(exclude_none=True)}")


@facts_app.command("set")
def facts_set(ctx: typer.Context, fact: str, value: str) -> None:
    """Set one fact, e.g. `highest_degree bachelor` or `work_authorization.status citizen`."""
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.begin() as conn:
        row = get_profile(conn)
        if row is None:
            _no_profile()
        facts = facts_of(row.eligibility_facts_json)
        policy = policy_of(row.eligibility_policy_json)
        try:
            if fact == "career_field":
                raise typer.BadParameter(
                    f"career_field is the field your {ROLE_TAXONOMY_FILE} declares, not a stored "
                    "fact; change it with `boardwatch profile role-taxonomy`"
                )
            elif fact == "field_of_study":
                new_facts = set_field_of_study(facts, catalog, value)
            else:
                new_facts = set_fact(facts, catalog, fact, value)
        except typer.BadParameter as exc:
            typer.echo(exc.message)
            raise typer.Exit(code=1) from exc
        save_eligibility(
            conn,
            facts_json=facts_payload(new_facts),
            policy_json=policy.model_dump(mode="json"),
        )
    if fact == "professional_licences":
        typer.echo("Updated professional licences")
    else:
        console.print(f"set {fact} = {value}")


@eligibility_app.command("run")
def run_cmd(ctx: typer.Context) -> None:
    """Evaluate every open posting that has no current-version verdict yet."""
    app_ctx = build_context(ctx.obj)
    try:
        stats = run_eligibility(app_ctx.engine, app_ctx.settings, console)
    except ProfileRowInvalid as exc:
        refuse_unusable_profile_row(exc)
    if stats.skipped_no_profile:
        console.print("no profile yet, run `boardwatch init` first")
        raise typer.Exit(code=1)
    console.print(f"evaluated {stats.evaluated} postings")


@eligibility_app.command("extract")
def extract_cmd(
    ctx: typer.Context,
    dry_run: bool = typer.Option(  # noqa: B008
        False,
        "--dry-run",
        help="Preview the LLM payload and destination for open postings; call no model.",
    ),
) -> None:
    """Opt-in LLM-assisted eligibility extraction (advisory). Off by default.

    The deterministic `eligibility run` stays authoritative; this command only ever adds
    additional `engine_kind='llm'` rows that `show` renders as advisory. When the LLM
    tier is off or uncredentialed this degrades to a one-line message instead of an
    error, and never calls a model.
    """
    # The advisory-only LLM tier is decision D-P3-13.
    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    if not settings.llm.eligibility_extraction:
        console.print(
            "LLM eligibility extraction is off; set llm.eligibility_extraction = true "
            "in config to enable"
        )
        return
    client = build_client(settings)
    if client is None:
        console.print(
            "LLM tier is off; enable it in config and set BOARDWATCH_LLM_API_KEY"
        )
        return

    with app_ctx.engine.connect() as conn:
        versions = current_posting_versions(conn, None)
    ordered = sorted(versions.values(), key=lambda cv: cv.posting_version_id)
    provider = settings.llm.provider or "unknown"
    model = settings.llm.model or "unknown"
    # build_client() (llm/factory.py) never passes base_url to AnthropicClient, so the
    # anthropic provider always talks to its hardcoded default regardless of config. Mirror
    # that here so the preview names the destination a request will actually reach.
    preview_base_url = settings.llm.base_url if provider != "anthropic" else None

    if dry_run:
        if not ordered:
            console.print("no open postings to preview")
            return
        for current in ordered:
            console.print(
                preview_text(
                    current.body_text, provider=provider, model=model,
                    base_url=preview_base_url,
                )
            )
        return

    with app_ctx.engine.connect() as conn:
        profile_row = get_profile(conn)
    if profile_row is None:
        _no_profile()
    if not ordered:
        console.print("no open postings to extract")
        return

    facts = engine_facts_of(profile_row.eligibility_facts_json, settings.config_dir)
    policy = policy_of(profile_row.eligibility_policy_json)
    catalog = load_rules(settings.config_dir)
    cache = ResponseCache(settings.data_dir / "llm-cache")

    console.print(
        preview_text(
            ordered[0].body_text, provider=provider, model=model,
            base_url=preview_base_url,
        )
    )
    # Two counters, deliberately. `attempted` is what bounds the loop; keying the
    # cap to successes instead would let unclassified failures run the ENTIRE
    # posting set, removing the only working call ceiling in the codebase.
    attempted = 0
    extracted = 0
    lane_death: LaneDeathReason | None = None
    # This lane is invoked standalone, so it owns its run: a degenerate pipeline run whose
    # only stage is the LLM extraction. Minting rather than writing NULL is what keeps
    # `run_id IS NULL` meaning "predates attribution" and nothing else.
    #
    # It is minted on the first posting reached, NOT conditioned on a row being written, and
    # that is deliberate rather than lazy: the id has to exist before extract_and_record can
    # write it, so there is no ordering in which a successful write precedes the mint. A
    # provider outage therefore records a finished run attributing zero rows — which is
    # correct HERE and would be wrong in run_eligibility. `extract` is an explicit user
    # action, so "I ran extract and it produced nothing" belongs in the ledger; the
    # eligibility preflight fires incidentally on every `top`, so minting there would turn
    # `runs` into a command log. The two rules differ because the invocations differ.
    run_id: int | None = None
    for current in ordered:
        if attempted >= settings.llm.max_calls_per_run:
            break
        if run_id is None:
            run_id = ensure_run(app_ctx.engine, None)
        attempted += 1
        try:
            with app_ctx.engine.begin() as conn:
                evaluation_id = extract_and_record(
                    conn,
                    posting_version_id=current.posting_version_id,
                    jd_text=current.body_text,
                    facts=facts,
                    policy=policy,
                    catalog=catalog,
                    client=client,
                    cache=cache,
                    provider=settings.llm.provider,
                    model=settings.llm.model,
                    run_id=run_id,
                )
        except LLMLaneDeadError as exc:
            lane_death = exc.reason
            break
        if evaluation_id is not None:
            extracted += 1
    # Fatal only when death was observed AND nothing landed: a partial run is a real partial
    # success, and zero-landed alone is a routine outcome. Computed once, above the ledger
    # write, because the same flag has to drive BOTH the durable status and the exit code —
    # a command that exits 1 while its own run row says `ok` makes the honest report the
    # ephemeral one. It is narrower than "the run wrote nothing": an unclassified provider
    # outage still finishes `ok` attributing zero rows, which the comment above deliberately
    # blesses. Only the case where the command itself declares failure is recorded as failure.
    lane_death_fatal = lane_death is not None and extracted == 0
    if run_id is not None:
        finish_run(
            app_ctx.engine,
            run_id,
            # The reason is read off the typed exception attribute, never parsed back out of
            # a message; this string is the ledger's rendering of it, not its classification.
            errors=(
                [f"eligibility extract: llm lane dead ({lane_death}); 0 of {attempted} extracted"]
                if lane_death_fatal
                else None
            ),
            status=RUN_FAILED if lane_death_fatal else RUN_OK,
        )
    console.print(f"extracted {extracted} of {attempted} attempted")
    if lane_death is not None:
        console.print(
            f"LLM lane stopped: the credential is unusable ({lane_death}). "
            "Remaining postings were not called."
        )
        if lane_death_fatal:
            raise typer.Exit(code=1)


@eligibility_app.command("summary")
def summary_cmd(ctx: typer.Context) -> None:
    """Counts per family and disposition across the funnel, plus how many open postings have
    no current-engine evaluation. This is how a user learns whether the catalog fires at all
    before trusting a hidden count."""
    app_ctx = build_context(ctx.obj)
    with app_ctx.engine.connect() as conn:
        try:
            identity = current_identity(conn, app_ctx.settings)
        except ProfileRowInvalid as exc:
            refuse_unusable_profile_row(exc)
        versions = current_posting_versions(conn, None)
        version_ids = [cv.posting_version_id for cv in versions.values()]
        evals = (
            current_evaluations_chunked(conn, version_ids, *identity)
            if identity is not None
            else {}
        )
        eval_ids = [eval_id for eval_id, _ in evals.values()]
        # Reuses `abstain`'s read rather than keeping a second copy of it. That copy bound
        # every eval id in ONE statement — 33,429 today, past SQLite's 32,766 cap — so it was
        # broken in exactly the way the funnel was, while this read is chunked and has a test
        # that binds over the cap. Folding per-rule counts up into families is exact:
        # summation over a coarser partition of the same rows.
        rule_counts = count_requirement_dispositions(conn, eval_ids)
    evaluated = len(evals)
    unevaluated = len(version_ids) - evaluated
    verdicts: Counter[str] = Counter(verdict for _, verdict in evals.values())
    by_family: Counter[tuple[str, str]] = Counter()
    for (rule_id, disposition), count in rule_counts.items():
        family = rule_id.split(":")[0] if rule_id else "(unknown)"
        by_family[(family, disposition)] += count

    console.print(f"evaluated: {evaluated} · no current-engine evaluation: {unevaluated}")
    if verdicts:
        console.print(
            "verdicts: " + ", ".join(f"{name} {count}" for name, count in sorted(verdicts.items()))
        )
    for (family, disposition), count in sorted(by_family.items()):
        console.print(f"  {family} · {disposition}: {count}")


@eligibility_app.command("abstain")
def abstain_cmd(ctx: typer.Context) -> None:
    """Abstain rate for EVERY rule in the catalog, including rules that have never fired.

    `summary` groups the rows that exist; this enumerates the catalog and joins the rows onto
    it. The difference is the entire point: a rule that has never been detected produces no
    row to group, so it is invisible to `summary` and visible here as `never fired`. That is
    the keystone invariant's monitoring requirement — a rule that cannot fire must be a
    reported failure, not silence.

    Scoped, like `summary`, to the CURRENT deterministic evaluation of each OPEN posting. So
    `never fired` means "never fired in this scope": a rule that only ever fired on postings
    that have since closed reports as never-fired here. The footer prints how many evaluations
    were examined so a scope of zero cannot be mistaken for a catalog of dead rules.
    """
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.connect() as conn:
        try:
            identity = current_identity(conn, app_ctx.settings)
        except ProfileRowInvalid as exc:
            refuse_unusable_profile_row(exc)
        versions = current_posting_versions(conn, None)
        version_ids = [cv.posting_version_id for cv in versions.values()]
        evals = (
            current_evaluations_chunked(conn, version_ids, *identity)
            if identity is not None
            else {}
        )
        eval_ids = [eval_id for eval_id, _ in evals.values()]
        counts = count_requirement_dispositions(conn, eval_ids)
        profile_row = get_profile(conn)
    na = (
        not_applicable_field_families(
            engine_facts_of(profile_row.eligibility_facts_json, app_ctx.settings.config_dir),
            catalog,
        )
        if profile_row is not None
        else frozenset()
    )
    report = build_abstain_report(catalog, counts, not_applicable_families=na)

    table = Table(title="per-rule abstain rate")
    # Fold rather than ellipsize: at 80 columns rich truncates rule_ids to a common prefix,
    # and `experience_years:total_years_minimum` / `..._preferred` then render identically.
    # The rule_id IS the report's key, so it can wrap but must never be abbreviated.
    table.add_column("rule", overflow="fold")
    table.add_column("observed", justify="right")
    table.add_column("met", justify="right")
    table.add_column("unmet", justify="right")
    table.add_column("abstained", justify="right")
    table.add_column("rate", justify="right")
    for rule in report.rules:
        if rule.not_applicable:
            rate, style = "not applicable", "dim"
        elif rule.never_fired:
            # Not "0%" — the rule produced no rows, so there is no rate to report.
            rate, style = "never fired", "yellow"
        elif rule.structurally_undecidable:
            # Fires, always abstains — but by schema design (no datum exists), not a fixable
            # blind spot, so it is dimmed apart from the red fixable 100%-abstains.
            rate, style = "100% (schema gap)", "dim"
        elif rule.fully_abstaining:
            rate, style = "100%", "red"
        else:
            # Guard the rounding: 1051/1052 formats as "100%" and would then be
            # character-identical to a rule that genuinely never decides, collapsing the two
            # states this report exists to keep apart.
            rounded = f"{rule.abstain_rate:.0%}"
            rate, style = (">99%" if rounded == "100%" else rounded), ""
        table.add_row(
            rule.rule_id, str(rule.observed), str(rule.met), str(rule.unmet),
            str(rule.unknown), rate, style=style or None,
        )
    console.print(table)

    console.print(
        f"{len(report.rules)} rules · {len(report.never_fired)} never fired · "
        f"{len(report.not_applicable)} not applicable · "
        f"{len(report.fully_abstaining_fixable)} fire but never decide · "
        f"{len(report.structurally_undecidable)} structurally undecidable · "
        f"{report.total_rows} rows across {len(evals)} evaluations"
    )
    if report.unattributed:
        console.print(f"[yellow]{report.unattributed} rows carry no rule_id[/yellow]")
    # Closed catalog, three dimensions: an undeclared rule_id, a family the catalog does not
    # declare, or a disposition token outside {met, unmet, unknown}. Each is a FAILURE, never
    # a new bucket. Print every one that fired before exiting, so a run is not diagnosed one
    # anomaly at a time.
    failed = False
    if report.out_of_catalog:
        console.print(
            f"[red]FAILURE: {report.out_of_catalog_rows} rows carry rule_ids the catalog does "
            f"not declare: {', '.join(report.out_of_catalog)}[/red]"
        )
        failed = True
    if report.out_of_catalog_families:
        console.print(
            f"[red]FAILURE: dispositions observed under families the catalog does not "
            f"declare: {', '.join(report.out_of_catalog_families)}[/red]"
        )
        failed = True
    if report.bad_dispositions:
        console.print(
            f"[red]FAILURE: dispositions outside the closed set {{met, unmet, unknown}}: "
            f"{', '.join(report.bad_dispositions)}[/red]"
        )
        failed = True
    if failed:
        raise typer.Exit(1)


def _worksheet_dir(settings: Settings, worksheet: Path | None) -> Path:
    return worksheet if worksheet is not None else settings.data_dir / _DEFAULT_WORKSHEET_DIRNAME


def _require_worksheet_dir(settings: Settings, worksheet: Path | None) -> Path:
    """Resolve the worksheet dir and fail loud if it does not exist.

    `Path.glob` and `load_labeled_set` both treat a missing directory as "no rows" —
    correct for a legitimate empty worksheet, wrong for a typo'd or unmounted `--worksheet`
    path, which would otherwise print a quiet "0 unlabeled" / all-zero tallies / "total 0"
    and exit 0, indistinguishable from real emptiness. An EXISTING but empty directory (0
    `*.jsonl` files, or every row already labeled) is NOT an error and must not raise here.
    """
    worksheet_dir = _worksheet_dir(settings, worksheet)
    if not worksheet_dir.is_dir():
        console.print(f"[red]worksheet directory not found: {worksheet_dir}[/red]")
        raise typer.Exit(2)
    return worksheet_dir


@label_app.command("request")
def label_request_cmd(
    ctx: typer.Context,
    worksheet: Path | None = typer.Option(  # noqa: B008
        None,
        "--worksheet",
        help="Directory of labeled-set *.jsonl worksheets "
        "(default {data_dir}/eligibility-labels).",
    ),
    out: Path | None = typer.Option(  # noqa: B008
        None,
        "--out",
        help="Output path for the label request JSON (default {worksheet}/label_request.json).",
    ),
) -> None:
    """Build an oracle-judge label request from every unlabeled row in the worksheet.

    Reads every `*.jsonl` file in `--worksheet`, selects rows with no `expected_verdict`
    yet, and writes one JD-blind-of-prior-guess request (`hint` dropped, per
    `build_label_request`'s independence contract) for the judge to answer.
    """
    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    catalog = load_rules(settings.config_dir)
    worksheet_dir = _require_worksheet_dir(settings, worksheet)
    rows: list[dict[str, Any]] = []
    for path in sorted(worksheet_dir.glob("*.jsonl")):
        rows.extend(read_worksheet(path))
    request_id = uuid.uuid4().hex
    # `any`: the answer key scores the seven families only, never `seniority_fit`, so the
    # labeling pass does not ask it.
    request = build_label_request(rows, catalog, request_id=request_id, target_band="any")
    out_path = out if out is not None else worksheet_dir / "label_request.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(request, indent=2), encoding="utf-8")
    console.print(f"wrote {out_path}")
    console.print(f"request_id={request_id} · {len(request['items'])} unlabeled")


@label_app.command("apply")
def label_apply_cmd(
    ctx: typer.Context,
    verdicts_path: Path = typer.Option(  # noqa: B008
        ..., "--verdicts", help="Path to the judge's verdicts JSON (a list of verdict objects)."
    ),
    worksheet: Path | None = typer.Option(  # noqa: B008
        None,
        "--worksheet",
        help="Directory of labeled-set *.jsonl worksheets "
        "(default {data_dir}/eligibility-labels).",
    ),
) -> None:
    """Apply oracle verdicts back into every worksheet file, preserving every other column.

    Runs each verdict through the ineligible-gate (`apply_oracle_verdicts`) and rewrites
    each `*.jsonl` worksheet file in place, one JSON object per line, same order and every
    pre-existing key preserved. Hard-negative rows (`applied/` prefix) accepted as
    `ineligible` are surfaced as a warning, not silently applied — you actually applied to
    those postings, so an ineligible verdict is a red flag worth a human look.
    """
    # Key preservation is M5; the hard-negative rows are H1.
    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    catalog = load_rules(settings.config_dir)
    worksheet_dir = _require_worksheet_dir(settings, worksheet)
    raw_verdicts: list[dict[str, Any]] = json.loads(verdicts_path.read_text(encoding="utf-8"))
    verdicts = [OracleVerdict(**item) for item in raw_verdicts]

    total_labeled = 0
    total_downgraded = 0
    total_overwritten = 0
    hard_negatives: list[str] = []
    by_verdict: dict[str, int] = {}
    for path in sorted(worksheet_dir.glob("*.jsonl")):
        rows = read_worksheet(path)
        merged_rows, result = apply_oracle_verdicts(rows, verdicts, catalog)
        path.write_text("".join(json.dumps(row) + "\n" for row in merged_rows), encoding="utf-8")
        total_labeled += result.labeled
        total_downgraded += result.downgraded
        total_overwritten += result.overwritten
        hard_negatives.extend(result.hard_negative_ineligible)
        for verdict_name, count in result.by_verdict.items():
            by_verdict[verdict_name] = by_verdict.get(verdict_name, 0) + count

    console.print(
        f"labeled {total_labeled} · downgraded {total_downgraded} · "
        f"overwritten {total_overwritten}"
    )
    if hard_negatives:
        console.print(
            f"[yellow]WARNING: hard-negative labels accepted as ineligible: "
            f"{', '.join(hard_negatives)}[/yellow]"
        )
    if by_verdict:
        console.print(
            "by_verdict: " + ", ".join(f"{k} {v}" for k, v in sorted(by_verdict.items()))
        )


@gate_app.command("request")
def gate_request_cmd(
    ctx: typer.Context,
    top: int = typer.Option(  # noqa: B008
        DEFAULT_TOP_N,
        "--top",
        help="Shortlist size to judge (default matches the pipeline's own shortlist, "
        "NOT `top`'s own default of 10 — the gate judges exactly what a run tailors).",
    ),
    out: Path | None = typer.Option(  # noqa: B008
        None,
        "--out",
        help="Output path for the gate request JSON (default {data_dir}/gate_request.json).",
    ),
) -> None:
    """Build a final-gate label request from the ranked shortlist's visible postings.

    Runs the same ranking `boardwatch top` shows, takes its visible postings, and builds
    one independence-preserving request row per posting (label = posting id, no `hint`,
    no prior engine verdict — `build_gate_request`/`build_label_request`'s contract).
    """
    # Imported here, not at module scope: cli.top_cmd's rank_open_postings is the shared
    # ranking path, but eligibility_cmd otherwise has no reason to depend on cli.top_cmd,
    # so the import stays local to the one command that needs it.
    from boardwatch.cli.top_cmd import NoProfileError, rank_open_postings

    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    catalog = load_rules(settings.config_dir)
    with app_ctx.engine.connect() as conn:
        profile_row = get_profile(conn)
    if profile_row is None:
        _no_profile()
    facts = engine_facts_of(profile_row.eligibility_facts_json, settings.config_dir)
    try:
        # `record_surfaced=False`: the request judges the shortlist and hands it straight back,
        # so it must not advance the queue. Consuming here suppressed every posting the gate had
        # just asked about, and the `boardwatch run` this handshake exists to feed then shortlisted
        # nothing for the whole `seen` TTL — the verdicts never reached an artifact.
        results = rank_open_postings(
            app_ctx.engine, settings, limit=top, record_surfaced=False
        )
    except NoProfileError:
        _no_profile()
    with app_ctx.engine.connect() as conn:
        versions = current_posting_versions(conn, None)
    request_id = uuid.uuid4().hex
    request = build_gate_request(
        results.visible, versions, facts, catalog, request_id=request_id,
        target_band=profile_row.target_seniority_band,
    )
    out_path = out if out is not None else settings.data_dir / "gate_request.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(request, indent=2), encoding="utf-8")
    console.print(f"wrote {out_path}")
    console.print(f"request_id={request_id} · {len(request['items'])} items")


@gate_app.command("apply")
def gate_apply_cmd(
    ctx: typer.Context,
    verdicts_path: Path = typer.Option(  # noqa: B008
        ...,
        "--verdicts",
        help="Path to the judge's gate verdicts JSON (a list of verdict objects).",
    ),
    top: int = typer.Option(  # noqa: B008
        DEFAULT_TOP_N,
        "--top",
        help="Shortlist size the verdicts were judged against (must match `gate request`'s "
        "--top); verdicts beyond this many are ignored, so a stale or tampered verdicts "
        "file cannot widen the gate past the shortlist it was built from.",
    ),
) -> None:
    """Apply final-gate verdicts to their postings' current OPEN versions.

    Runs each verdict through the same accept-then-keystone-span gate `record_gate_verdict`
    applies, and writes one `engine_kind='llm'` / `engine_version='final_gate:...'` row per
    posting under the user's STORED facts and policy (never the labeling pass's all-blocker
    reference policy, which would attribute the row to an identity nothing evaluated under).
    Demoted postings (written `ineligible`) are printed as a warning, mirroring `label apply`'s
    hard-negative warning.

    The rows name no judge — the verdicts came from whatever agent session produced the file —
    so no gate read acts on them: the queue, the run's lane split and `top` all key a verdict on
    the judge that reached it. They are recorded, and a lead is held or released on them
    only once a named judge re-judges it.
    """
    # Keying a gate read on the judge that reached the verdict is T161.
    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    catalog = load_rules(settings.config_dir)
    with app_ctx.engine.connect() as conn:
        profile_row = get_profile(conn)
    if profile_row is None:
        _no_profile()
    facts = engine_facts_of(profile_row.eligibility_facts_json, settings.config_dir)
    policy = policy_of(profile_row.eligibility_policy_json)
    raw_verdicts: list[dict[str, Any]] = json.loads(verdicts_path.read_text(encoding="utf-8"))
    truncated = len(raw_verdicts) - top
    if truncated > 0:
        console.print(
            f"[yellow]{truncated} verdicts beyond --top {top} ignored[/yellow]"
        )
    verdicts = [OracleVerdict(**item) for item in raw_verdicts[:top]]

    with app_ctx.engine.connect() as conn:
        versions = current_posting_versions(conn, None)
    # D-019: a standalone stage (no pipeline above it) either receives a run_id or mints
    # one via ensure_run, so every attributable row is attributable and run_id IS NULL
    # keeps its one meaning ("predates attribution"). Mirrors `eligibility extract`'s own
    # standalone-LLM-lane pattern just above. Gated on there being at least one verdict to
    # apply — same guard `run_eligibility` uses (D-019) — so an empty/no-op invocation does
    # not log a run.
    run_id: int | None = ensure_run(app_ctx.engine, None) if verdicts else None
    with app_ctx.engine.begin() as conn:
        result = apply_gate_verdicts(
            conn, verdicts, versions=versions, facts=facts, policy=policy, catalog=catalog,
            run_id=run_id,
        )
    if run_id is not None:
        finish_run(app_ctx.engine, run_id)

    console.print(
        f"judged {result.judged} · ineligible {result.ineligible} · "
        f"downgraded {result.downgraded}"
    )
    if result.demoted_labels:
        console.print(
            f"[yellow]WARNING: demoted to ineligible: "
            f"{', '.join(result.demoted_labels)}[/yellow]"
        )


@eligibility_app.command("leveling")
def leveling_cmd(
    ctx: typer.Context,
    min_n: int = typer.Option(  # noqa: B008
        DEFAULT_MIN_N, "--min-n", min=1,
        help="Smallest number of postings a (board, level token) group needs to be listed.",
    ),
) -> None:
    """Propose leveling bindings from the judge's own seniority answers. Read-only.

    Groups the current judge identity's `seniority_fit` readings by board and trailing level
    token ("Software Engineer 5"), and prints the shipped scheme that agrees with the judge for
    every token a board shows, as a `leveling-bindings.yaml` block to review and paste. A group
    no scheme agrees with is listed UNMATCHED, never forced. Opens the store read-only and writes
    nothing.
    """
    settings = load_settings(data_dir=ctx.obj)
    try:
        engine = get_readonly_engine(settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms)
        typer.echo(leveling_report(engine, settings, min_n))
    except (FileNotFoundError, LevelingReportError) as exc:
        console.print(f"cannot build the report: {exc}", markup=False)
        raise typer.Exit(code=1) from exc


@eligibility_app.command("score")
def score_cmd(
    ctx: typer.Context,
    worksheet: Path | None = typer.Option(  # noqa: B008
        None,
        "--worksheet",
        help="Directory of labeled-set *.jsonl worksheets "
        "(default {data_dir}/eligibility-labels).",
    ),
) -> None:
    """Precision report against the human-verified labeled set.

    Exits non-zero when the labeled set contains at least one reference INELIGIBLE case
    and the set misses the precision bar, has an INELIGIBLE verdict without a quoted span, or
    has too few human-audited cases: a set labeled only by the oracle cannot pass on precision
    alone.
    """
    # This is Gate P5 (PROGRAM.md §3.P5); the exit condition is `meets_ship_gate()`, the
    # mechanical audit drain (M1).
    app_ctx = build_context(ctx.obj)
    settings = app_ctx.settings
    catalog = load_rules(settings.config_dir)
    worksheet_dir = _require_worksheet_dir(settings, worksheet)
    cases = load_labeled_set(worksheet_dir)
    report = score(cases, catalog)

    precision_str = f"{report.precision:.0%}" if report.precision is not None else "undefined"
    console.print(
        f"total {report.total} · predicted_ineligible {report.predicted_ineligible} · "
        f"true_ineligible {report.true_ineligible}"
    )
    console.print(f"precision: {precision_str} · meets_gate: {report.meets_gate()}")
    if report.span_violations:
        console.print(f"[red]span violations: {', '.join(report.span_violations)}[/red]")
    if report.false_positives:
        console.print(
            "[red]false positives: "
            + ", ".join(f"{m.label} (expected {m.expected})" for m in report.false_positives)
            + "[/red]"
        )
    console.print(f"audited: {report.audited_coverage:.0%}")
    if report.audited_coverage < SHIP_AUDIT_COVERAGE_BAR:
        console.print(
            "[yellow]NOT integrity-anchored; audit more of the labeled set before relying on "
            "this precision[/yellow]"
        )
    if report.is_measurable and not report.meets_ship_gate():
        raise typer.Exit(1)


@policy_app.callback(invoke_without_command=True)
def policy_root(ctx: typer.Context) -> None:
    """Show the materialised severity for every declared family."""
    if ctx.invoked_subcommand is not None:
        return
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.connect() as conn:
        row = get_profile(conn)
    if row is None:
        _no_profile()
    policy = policy_of(row.eligibility_policy_json)
    materialised = catalog.materialised_policy(policy)
    for family in catalog.families:
        console.print(f"{family.id}: {materialised[family.id]}")


@policy_app.command("set")
def policy_set(ctx: typer.Context, family: str, choice: str) -> None:
    """Set one family's severity to blocker, preference or ignore."""
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.begin() as conn:
        row = get_profile(conn)
        if row is None:
            _no_profile()
        facts = facts_of(row.eligibility_facts_json)
        policy = policy_of(row.eligibility_policy_json)
        try:
            new_policy = set_policy(policy, catalog, family, choice)
        except typer.BadParameter as exc:
            typer.echo(exc.message)
            raise typer.Exit(code=1) from exc
        save_eligibility(
            conn,
            facts_json=facts_payload(facts),
            policy_json=new_policy.model_dump(mode="json"),
        )
    console.print(f"set policy {family} = {choice}")


@policy_app.command("ceiling")
def policy_ceiling(ctx: typer.Context, family: str, years: int) -> None:
    """Set one family's near-miss ceiling: the highest `required` years bar that abstains.

    Stretch tolerance is a per-user preference, so it is stored on the profile
    beside severity rather than as a `rules.yaml` override — an override replaces the whole
    catalog and nothing would detect it drifting from the bundled one.
    """
    # Stretch tolerance as a per-user preference is D-480 D1.
    app_ctx = build_context(ctx.obj)
    catalog = load_rules(app_ctx.settings.config_dir)
    with app_ctx.engine.begin() as conn:
        row = get_profile(conn)
        if row is None:
            _no_profile()
        facts = facts_of(row.eligibility_facts_json)
        policy = policy_of(row.eligibility_policy_json)
        try:
            new_policy = set_ceiling(policy, catalog, family, years)
        except typer.BadParameter as exc:
            typer.echo(exc.message)
            raise typer.Exit(code=1) from exc
        save_eligibility(
            conn,
            facts_json=facts_payload(facts),
            policy_json=new_policy.model_dump(mode="json"),
        )
    console.print(f"set near-miss ceiling {family} = {years}")


@policy_app.command("degree-field")
def policy_degree_field(ctx: typer.Context, choice: str) -> None:
    """Decide a degree bar that names a field on its level alone (`ignore`) or not (`compare`).

    `ignore` means any degree at or above the bar's level qualifies, whatever its field; a bar
    above your level still fails. A per-user preference, stored beside severity.
    """
    # D-651: the layout-only degree bar this preference governs.
    if choice not in ("compare", "ignore"):
        typer.echo(f"choice must be compare or ignore, got {choice!r}")
        raise typer.Exit(code=1)
    app_ctx = build_context(ctx.obj)
    with app_ctx.engine.begin() as conn:
        row = get_profile(conn)
        if row is None:
            _no_profile()
        facts = facts_of(row.eligibility_facts_json)
        policy = policy_of(row.eligibility_policy_json)
        new_policy = policy.model_copy(update={"degree_field_of_study": choice})
        save_eligibility(
            conn,
            facts_json=facts_payload(facts),
            policy_json=new_policy.model_dump(mode="json"),
        )
    console.print(f"set degree field of study = {choice}")


def _short(identity: tuple[str, str]) -> str:
    return f"{identity[0][:8]}/{identity[1][:8]}"


@eligibility_app.command("archive")
def archive_cmd(
    ctx: typer.Context,
    keep: int = typer.Option(
        2, "--keep", min=0,
        help="Superseded identities to keep live besides the current one, newest first.",
    ),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually move. Without it this only counts."
    ),
) -> None:
    """Move superseded identities' deterministic rows to `archive/eligibility.db`.

    A row moves only where the current identity has already evaluated the same open posting's
    current version after it, so no command's answer changes. Rows of closed postings, older
    versions, LLM-referenced inputs, versions not yet evaluated under the current identity and
    the runs the delivery-drought check reads stay. Counts by default; `--apply` holds the scan
    lease, copies, checks every copied row against its original, then deletes. The store file
    shrinks only after a VACUUM, which this does not run.
    """
    # T370. Counting opens the store read-only and builds no write engine, so it can neither
    # create the data dir nor migrate it. `--apply` migrates inside the lease (`postings refetch`).
    settings = load_settings(data_dir=ctx.obj)
    with ExitStack() as held_lease:
        engine = None
        if apply_:
            try:
                held_lease.enter_context(scan_lease(settings))
            except ScanLockHeldError as exc:
                typer.echo(f"archive refused: {exc}")
                raise typer.Exit(code=2) from None
            # From the same `settings`, never a second `load_settings`: the lease, the identity, the
            # archive path and the engine must all name one data dir.
            engine = get_engine(settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms)
            ensure_schema(engine)
        try:
            reader = get_readonly_engine(
                settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms
            )
        except FileNotFoundError as exc:
            console.print(f"archive: {exc}", markup=False)
            raise typer.Exit(code=1) from exc

        def identity_now() -> tuple[str, str] | None:
            with reader.connect() as conn:
                try:
                    return current_identity(conn, settings)
                except ProfileRowInvalid as exc:
                    refuse_unusable_profile_row(exc)

        identity = identity_now()
        if identity is None:
            _no_profile()
        with reader.connect() as conn:
            window = window_run_ids(conn)
        floor = min(window) if window else None
        if engine is None:
            _print_archive(plan_archive(reader, identity, keep, floor), settings.data_dir, False)
            return
        try:
            plan = archive_superseded(
                engine, settings.data_dir, identity, keep, floor, identity_now
            )
        except (
            ArchiveIdReuse, ArchiveIdentityChanged, ArchiveMismatch, ArchiveTriggerMissing
        ) as exc:
            typer.echo(f"archive refused: {exc}")
            raise typer.Exit(code=2) from None
    _print_archive(plan, settings.data_dir, True)


def _print_archive(plan: ArchivePlan, data_dir: Path, moved: bool) -> None:
    kept = ", ".join(_short(i) for i in plan.kept) or "none"
    older = len(plan.superseded)
    typer.echo(
        f"archive: current identity {_short(plan.current)}; kept live: {kept}; "
        f"{older} older identit{'y' if older == 1 else 'ies'}"
    )
    counts = ", ".join(
        f"{table.removeprefix('eligibility_')} {n}" for table, n in plan.rows.items()
    )
    typer.echo(f"  {'moved' if moved else 'would move'}: {counts} -> {archive_path(data_dir)}")
    if moved:
        typer.echo(
            "  space returned to SQLite's free list and reused by later inserts; run VACUUM in "
            "a no-run window to shrink the file itself"
        )
    else:
        typer.echo("  re-run with --apply to move")
