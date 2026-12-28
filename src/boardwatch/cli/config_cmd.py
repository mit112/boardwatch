"""boardwatch config show|set (§2.3, D17). Validates against the supported-key table;
writes config.toml via tomli-w (stdlib has no writer), round-tripping the raw dict so a
user's unknown-but-harmless keys survive a set."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable
from typing import Any

import tomli_w
import typer
from pydantic import BaseModel, ValidationError
from rich.console import Console

from boardwatch.cli._json_out import emit_json, narrative
from boardwatch.cli.context import build_context
from boardwatch.core.features import FEATURE_BY_KEY, SETTABLE_FEATURE_KEYS
from boardwatch.core.secrets import LLM_API_KEY_ENV, resolve_secret
from boardwatch.core.settings import LLMTier, NotifyTier, Settings, load_settings
from boardwatch.notify.webhook import WEBHOOK_URL_ENV
from boardwatch.pipeline.runner import LANE_FACTORIES
from boardwatch.scan.sweep import HEAD_SCAN_PROVIDERS

config_app = typer.Typer(no_args_is_help=True, help="Show or change settings.")
console = Console()


def _lane_names(raw: str) -> list[str]:
    """`lanes_enabled` from one CLI string. A LIST, not a tuple: this value is written straight
    into config.toml by `tomli_w`, which has no tuple form. Pydantic coerces it back on load.

    Blank (and any all-whitespace entry) disarms every lane rather than registering a lane
    named "", which would then be reported as unknown on every run.
    """
    return [part.strip() for part in raw.split(",") if part.strip()]


def _head_scan_providers(raw: str) -> list[str]:
    """`head_scan_providers` from one CLI string, refused when a name has no head scan. Checked here
    only, as `lanes_enabled` is: a scan reports a name outside the catalog and arms nothing."""
    names = _lane_names(raw)
    for name in names:
        if name not in HEAD_SCAN_PROVIDERS:
            raise ValueError(
                f"{name!r} has no head scan; known: {', '.join(sorted(HEAD_SCAN_PROVIDERS))}"
            )
    return names


class UnknownLane(ValueError):
    """A `lanes_enabled` entry with no row in `pipeline.runner.LANE_FACTORIES`."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"{name!r} is not a lane; known lanes: {', '.join(sorted(LANE_FACTORIES))}"
        )
        self.name = name


def _enabled_lanes(raw: str) -> list[str]:
    """`lanes_enabled` from one CLI string, refused when a name is outside the lane catalog.

    Checked HERE, at `config set` time only. `Settings` must keep accepting any name: a
    load-time refusal would stop every command, the daily run included, over one stale lane
    name, where the runner reports an unknown name into the run's errors and skips it.
    """
    names = _lane_names(raw)
    for name in names:
        if name not in LANE_FACTORIES:
            raise UnknownLane(name)
    return names


def _search_hubs(raw: str) -> list[str]:
    """`lane_search_hubs` from one CLI string, as a JSON array.

    **NOT comma-separated, unlike `lanes_enabled`, and that difference is the whole point.** A
    hub is a human place name and the ones LinkedIn's `location=` accepts CONTAIN a comma —
    "Austin, TX". Cast through `_lane_names` this value split into two hubs, "Austin" and "TX",
    and the lane searched two places the user never named while reporting that it had searched
    theirs. `"Austin, TX,Boston, MA"` became four. There is no separator a place name cannot
    contain, so the fix is a representation that QUOTES its elements rather than a different
    delimiter to split on.

    A LIST, not a tuple, for the same reason `_lane_names` returns one: the value is written
    straight into config.toml by `tomli_w`, which has no tuple form, and pydantic coerces it back
    to a tuple on load. That also makes the round trip exact — TOML's array of strings is the
    same shape as the JSON array accepted here.

    Blank disables hub nets, matching the inert default, rather than registering a hub named "".
    """
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            "expected a JSON array of hub names, e.g. "
            '\'["Austin, TX", "Boston, MA"]\' (a hub name contains a comma, so a bare '
            "comma-separated list cannot express one)"
        ) from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(
            'expected a JSON ARRAY OF STRINGS, e.g. \'["Austin, TX", "Boston, MA"]\', '
            f"got {parsed!r}"
        )
    return [item.strip() for item in parsed if item.strip()]


# key → (caster, "takes effect", units note). weights.* are nested under [weights].
# Every scalar `Settings` field except the two paths, which are CLI/env-level and not settable
# here. `test_every_scalar_setting_is_reachable_from_the_cli` asserts that exhaustively, because
# this is a hand-maintained mirror of `Settings` and it silently drifted once: `seen_ttl_days`,
# `location_filter_mode`, `reap_stale_after_hours`, `zero_skill_coverage_prior` and
# `recency_half_life_days` all shipped invisible to `config show` and unsettable by `config set`,
# while the README promised the command "prints every key". Range and enum validation happens by
# constructing a `Settings` with the new value, so a caster here only has to parse.
# Annotated because the lane-list casters return lists while every other one is a scalar type;
# without this mypy joins them to `object` and the call below stops type-checking.
def _str_to_bool(raw: str) -> bool:
    v = raw.strip().lower()
    if v in {"true", "1", "yes", "on"}:
        return True
    if v in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"expected a boolean (true/false), got {raw!r}")


_SCALAR_KEYS: dict[str, tuple[Callable[[str], Any], str, str]] = {
    "per_host_delay_seconds": (float, "next scan", "seconds, floor 0.25"),
    "pace_from_request_start": (
        _str_to_bool,
        "next scan",
        "true measures the per-host delay between request STARTS (a true 1/delay ceiling); "
        "false, the default, measures it from the previous request's END",
    ),
    "retry_attempts": (int, "next scan", "total attempts 1–10 (1 = no retry)"),
    "fetch_deadline_seconds": (
        float, "next scan", "wall-clock seconds one request may take, all attempts included"
    ),
    "scan_workers": (int, "next scan", "1–32"),
    "board_deadline_seconds": (
        float, "next scan", "wall-clock seconds one board may take before it is recorded failed"
    ),
    "listing_gate": (
        _str_to_bool,
        "next scan",
        "skip the detail fetch of a posting whose listing already fails the ranker's vetoes",
    ),
    "follow_board_moves": (
        _str_to_bool, "next run", "follow ATS moves after three consecutive dead pipeline scans"
    ),
    "detail_fetch_budget": (
        int, "next scan", "per-posting detail fetches per board per scan, 1–10000"
    ),
    "head_scan_providers": (
        _head_scan_providers,
        "next scan",
        "comma-separated providers read only to what is new on most nights, with a full listing "
        "every full_sweep_nights; blank disarms",
    ),
    "full_sweep_nights": (
        int, "next scan", "nights between full listings of a board on a head-scan provider, ≥1"
    ),
    "validator_max_age_hours": (
        int,
        "next scan",
        "hours after which a board's cached ETag/Last-Modified is dropped and refetched "
        "unconditionally, ≥1",
    ),
    "seen_ttl_days": (
        int, "next top/run", "days a surfaced-but-unbuilt lead stays suppressed, ≥1"
    ),
    "dormant_board_days": (
        int, "next top/run", "days without a new job after which a board's old jobs are held, ≥1"
    ),
    "reap_stale_after_hours": (
        int, "next run", "age at which an unfinished run row is treated as crashed, ≥1"
    ),
    "location_filter_mode": (str, "next top", "soft (rank only) or hard (veto)"),
    "zero_skill_coverage_prior": (
        float, "next top", "score given when a posting lists no detectable skills, [0,1]"
    ),
    "recency_half_life_days": (float, "next top", "days at which the recency score halves"),
    "busy_timeout_ms": (int, "next command", "SQLite busy timeout in milliseconds"),
    "lanes_enabled": (
        _enabled_lanes, "next run", "comma-separated lane names; blank disarms every lane"
    ),
    "death_probe_last_hosts": (
        _lane_names,
        "next run",
        "comma-separated hosts the death probe asks after every other due posting; blank clears",
    ),
    "lane_search_hubs": (
        _search_hubs,
        "next run",
        'JSON array of LinkedIn search hubs, e.g. \'["Austin, TX", "Boston, MA"]\'; '
        "blank disables hub nets",
    ),
    "lane_github_lists": (
        _lane_names,
        "next run",
        "comma-separated owner/repo GitHub job lists, e.g. "
        "SimplifyJobs/New-Grad-Positions,vanshb03/New-Grad-2027; blank reads none",
    ),
    "lane_new_companies_per_run": (
        int, "next run", "companies one lane may ADD per run, ≥0 (already-known ones are free)"
    ),
    "lane_posting_budget": (int, "next run", "JD-body requests one lane may make per run, ≥1"),
    "lane_search_pages": (
        int,
        "next run",
        "search pages one lane requests per facet, ≥1 (1 = the single page that shipped)",
    ),
    "lane_hub_combos_per_run": (
        int, "next run", "LinkedIn term/hub combinations searched per run, ≥0"
    ),
    "lane_company_combos_per_run": (
        int,
        "next run",
        "per-company LinkedIn search cells per run, ≥0 (0 = off). Each cell asks your FIRST "
        "target title at one watched company, and takes at least one slot from "
        "lane_new_companies_per_run. The title never rotates, so reorder profile target_titles "
        "to change which role is asked at every employer",
    ),
    "lane_hub_distance_miles": (
        int, "next run", "LinkedIn hub search radius in miles, ≥0"
    ),
    "indeed_search_pages": (
        int,
        "next run",
        "search pages the indeed lane requests per facet, ≥1 (1 = the measured single page)",
    ),
    "indeed_results_per_page": (
        int,
        "next run",
        "hits the indeed lane asks for per search page, 1–100 (100 is the measured maximum)",
    ),
    # `str` and not `Path`: the value is written straight into `config.toml`, and a `Path` is not
    # TOML-serializable. `Settings` coerces it back to a `Path` on load.
    "jobapps_discovery_dir": (
        str,
        "next run",
        "absolute path to job-apps' discovery output (its APPLY_QUEUE); the jobapps lane "
        "reports an error without it",
    ),
    "jobapps_queue_dir": (
        str,
        "next run",
        "absolute path to job-apps' PROMOTED queue (APPLY_QUEUE); read in addition to "
        "jobapps_discovery_dir, because a promoted posting leaves the discovery tree",
    ),
    "death_probe_budget": (
        int,
        "next run",
        "liveness probes per run against postings no board scan enumerates, ≥0 (0 disarms it)",
    ),
    "death_probe_company_budget": (
        int,
        "next run",
        "ATS list-endpoint reads per run, one per company, against providers that publish a "
        "whole board (ashby/greenhouse/lever), ≥0 (0 disarms that half)",
    ),
    "death_probe_ttl_hours": (
        int, "next run", "hours before such a posting may be probed again, ≥1"
    ),
    "form_question_fetch_budget": (
        int,
        "next run",
        "Greenhouse application forms fetched per queue sync, looking for a citizenship or "
        "export-control hard stop the JD never states, ≥0 (0 disarms it)",
    ),
    "slate_ceiling": (
        int,
        "next run",
        "most leads one run may deliver; the slate grows past --top only by every tier 0-1 lead "
        "(entry-marked software titles for an entry-band profile, and decided-eligible software "
        "leads); above gate.depth the gate judges up to this many leads per run (seat cost), "
        "≥0 (0 = exactly --top)",
    ),
    "slate_direct_share": (
        float,
        "next run",
        "share of each ranked tier given to leads whose apply link goes straight to a form "
        "the fill tool handles (apply-routes.toml auto_hosts); reorders within a tier only, "
        "[0,1] (0 = rank by score alone)",
    ),
}
_WEIGHT_KEYS = {"skill_coverage", "title_match", "recency", "location_fit"}


# notify.* live under [notify]; both are booleans, take effect on next notify.
_NOTIFY_KEYS = {
    "notify.desktop_enabled": "next notify",
    "notify.webhook_enabled": "next notify",
}

# gate.* live under [gate]: the headless final-eligibility judge (T42). The ONE tier that spends
# money when on — and `Settings` ignores a misspelt key silently, so this read-back is the only
# CLI check that a `[gate]` edit landed at all (D-482). A hand-kept mirror of `GateTier`, the
# same shape as `_SCALAR_KEYS`; `test_every_gate_field_is_printed_by_config_show` holds the two
# equal, because a hand-kept mirror drifted once before. Read-only here: arming the judge is a
# deliberate hand edit of config.toml, not a toggle.
_GATE_KEYS: dict[str, str] = {
    "enabled": "opt-in headless final-eligibility judge; spends money when true; next run",
    "claude_config_dir": (
        "CLAUDE_CONFIG_DIR of the headless call, passed verbatim (~ is not expanded); next run"
    ),
    "model": "claude model alias, e.g. haiku; next run",
    "batch_size": "leads per call, ≥1; next run",
    "call_timeout_s": "seconds per call, ≥1; next run",
    "limit_wait_s": (
        "most seconds one full run waits, in total, for the judge's usage limit to lift; "
        "0 = never wait; next run"
    ),
    "effort": "claude --effort level (low|medium|high|xhigh|max); unset = CLI default; next run",
    "depth": "leads JUDGED, against --top delivered; 0 = only the shortlist; next run",
    "refresh_budget": (
        "standing-queue leads re-judged per run when their gate reading is stale; 0 = off; "
        "next run"
    ),
    "backlog_budget": (
        "unjudged in-field postings below the judged slate sent to the judge per run; 0 = off; "
        "next run"
    ),
    "value_model_min_readings": (
        "readings the judge must have under its current identity before the value model "
        "trains; next run"
    ),
    "backlog_value_order": (
        "send the backlog by the value model's P(good), after ever-eligible postings and a "
        "random exploration share; off = newest first; next run"
    ),
    "backlog_exploration_share": (
        "share of the backlog budget drawn at random as the value order's control, 0-1; "
        "next run"
    ),
    "second_read": (
        "ask a second, narrower question about a lead whose level the judge read as unclear; a "
        "quoted no is held as seniority_hold holds one; next run"
    ),
    "unwanted_work": (
        "kinds of work you do not want, one phrase each; the second read holds a lead whose "
        "daily work is one of them, whatever its title says; next run"
    ),
    "seniority_hold": (
        "hold a lead for review when the judge reads its BODY as above the target band; "
        "off = the reading is still recorded, just not acted on; next run"
    ),
}

_SECRET_LEAF_NAMES = frozenset({"api_key", "token", "secret", "password", "webhook_url"})


def _is_secret_key(name: str) -> bool:
    return name in _SECRET_LEAF_NAMES or name.endswith("_api_key")


def _find_secret_key(raw: dict[str, Any], prefix: str = "") -> str | None:
    """Dotted path of the first reserved secret key at any depth in raw, or None.
    Recurses through nested tables (dict) and arrays-of-tables (list). Returns a PATH
    only, never a value (secrets contract, P0-3 D-P0-3-5)."""
    for key, value in raw.items():
        path = f"{prefix}{key}"
        if _is_secret_key(key):
            return path
        found = _find_secret_in_value(value, path)
        if found is not None:
            return found
    return None


def _find_secret_in_value(value: Any, path: str) -> str | None:
    """Walk a config value for a reserved secret key; returns a PATH or None, never a value."""
    if isinstance(value, dict):
        return _find_secret_key(value, f"{path}.")
    if isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_secret_in_value(item, f"{path}[{index}]")
            if found is not None:
                return found
    return None


_TIER_MODELS: dict[str, type[BaseModel]] = {"llm": LLMTier, "notify": NotifyTier}


class SecretInConfig(Exception):
    """config.toml already contains a reserved secret key; refuse to reserialize it."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


def toggle_feature(settings: Settings, key: str, on: bool) -> tuple[bool, bool]:
    """Persist a boolean feature toggle to config.toml. Shared by `config set` and
    `settings toggle` so the secret guard, validation, and build_context side effect never
    diverge. Returns (old, new). Raises SecretInConfig if config.toml already holds a secret."""
    config_file = settings.config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
    existing = _find_secret_key(raw)
    if existing is not None:
        raise SecretInConfig(existing)
    table, leaf = key.split(".", 1)
    old = FEATURE_BY_KEY[key].read(settings)
    _TIER_MODELS[table](**{**getattr(settings, table).model_dump(), leaf: on})  # validation
    raw.setdefault(table, {})[leaf] = on
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_bytes(tomli_w.dumps(raw).encode("utf-8"))  # round-trips unknown keys
    build_context(settings.data_dir)  # parity with other commands
    return old, on


#: `llm.*`, in the order `show` prints them: leaf, units, effect. Units and effect are `None`
#: where the setting has neither, which is what `_shown` writes into the JSON — one shape for
#: every key beats a shape per group, because a consumer can only write one accessor.
_LLM_KEYS: tuple[tuple[str, str | None, str | None], ...] = (
    ("enabled", None, "opt-in LLM tier"),
    ("provider", None, None),
    ("model", None, None),
    ("base_url", None, None),
    ("eligibility_extraction", None, None),
    ("resume_tailoring", None, None),
    ("resume_tailoring_via_agent", None, None),
    ("max_calls_per_run", "≥1", None),
)


def _shown(
    value: object, default: object, *, units: str | None = None, effect: str | None = None
) -> dict[str, object]:
    """One `config show --json` key. EVERY key has these four fields, `None` where one does not
    apply, so `payload[k]["value"]` works for all of them; three shapes here meant a consumer
    got `TypeError: string indices must be integers` on the secrets and the llm flags."""
    return {"value": value, "default": default, "units": units, "effect": effect}


@config_app.command("show")
def show(
    ctx: typer.Context,
    as_json: bool = typer.Option(
        False, "--json", help="Emit one JSON object instead of lines."
    ),
) -> None:
    """Every setting with its value, its default and what it affects; secrets as set/unset."""
    settings = load_settings(data_dir=ctx.obj)
    defaults = Settings(data_dir=settings.data_dir, config_dir=settings.config_dir)
    out = narrative(as_json, console)
    payload: dict[str, object] = {}
    for key, (_caster, effect, units) in _SCALAR_KEYS.items():
        cur, dflt = getattr(settings, key), getattr(defaults, key)
        payload[key] = _shown(cur, dflt, units=units, effect=effect)
        out.print(f"{key} = {cur} (default {dflt}; {units}; {effect})")
    # A per-lane mapping, so not in `_SCALAR_KEYS`: printed here, set only by hand in config.toml.
    key = "lane_new_companies_per_run_overrides"
    cur, dflt = getattr(settings, key), getattr(defaults, key)
    units = 'lane name -> int ≥0 or "unlimited"; hand-edit only'
    payload[key] = _shown(cur, dflt, units=units, effect="next run")
    out.print(f"{key} = {cur} (default {dflt}; {units}; next run)")
    for key in sorted(_WEIGHT_KEYS):
        cur, dflt = getattr(settings.weights, key), getattr(defaults.weights, key)
        payload[f"weights.{key}"] = _shown(cur, dflt, units="[0,1]", effect="next top")
        out.print(f"weights.{key} = {cur} (default {dflt}; [0,1]; next top)")
    llm, llm_defaults = settings.llm, defaults.llm
    for leaf, llm_units, llm_effect in _LLM_KEYS:
        cur, dflt = getattr(llm, leaf), getattr(llm_defaults, leaf)
        payload[f"llm.{leaf}"] = _shown(cur, dflt, units=llm_units, effect=llm_effect)
    out.print(
        f"llm.enabled = {llm.enabled} (opt-in LLM tier; provider={llm.provider}, model={llm.model})"
    )
    out.print(f"llm.base_url = {llm.base_url}")
    out.print(f"llm.eligibility_extraction = {llm.eligibility_extraction}")
    out.print(f"llm.resume_tailoring = {llm.resume_tailoring}")
    out.print(f"llm.resume_tailoring_via_agent = {llm.resume_tailoring_via_agent}")
    out.print(f"llm.max_calls_per_run = {llm.max_calls_per_run} (default 50; ≥1)")
    present = "set" if resolve_secret(LLM_API_KEY_ENV) is not None else "unset"
    payload["llm.api_key"] = _shown(present, None, effect=LLM_API_KEY_ENV)
    out.print(f"llm.api_key: {present} (via {LLM_API_KEY_ENV})")
    for leaf, note in _GATE_KEYS.items():
        cur, dflt = getattr(settings.gate, leaf), getattr(defaults.gate, leaf)
        payload[f"gate.{leaf}"] = _shown(cur, dflt, effect=note)
        out.print(f"gate.{leaf} = {cur} (default {dflt}; {note})")
    for key, effect in _NOTIFY_KEYS.items():
        leaf = key.split(".", 1)[1]
        cur = getattr(settings.notify, leaf)
        dflt = getattr(defaults.notify, leaf)
        payload[key] = _shown(cur, dflt, units="true/false", effect=effect)
        out.print(f"{key} = {cur} (default {dflt}; true/false; {effect})")
    present = "set" if resolve_secret(WEBHOOK_URL_ENV) is not None else "unset"
    payload["notify.webhook_url"] = _shown(present, None, effect=WEBHOOK_URL_ENV)
    out.print(f"notify.webhook_url: {present} (via {WEBHOOK_URL_ENV})")
    if as_json:
        emit_json(payload)


@config_app.command("set")
def set_(ctx: typer.Context, key: str, value: str) -> None:
    settings = load_settings(data_dir=ctx.obj)
    config_file = settings.config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}

    existing_secret = _find_secret_key(raw)
    if existing_secret is not None:
        console.print(
            f"[red]refusing to write: config.toml must not contain secrets; found "
            f"reserved key {existing_secret!r}. Remove it and put credentials in the "
            f"environment instead (e.g. {LLM_API_KEY_ENV} or {WEBHOOK_URL_ENV}).[/red]"
        )
        raise typer.Exit(code=1)
    if _is_secret_key(key.rsplit(".", 1)[-1]):
        console.print(
            f"[red]secrets do not belong in config.toml; set the matching environment "
            f"variable instead of {key!r} (e.g. {LLM_API_KEY_ENV} or {WEBHOOK_URL_ENV}).[/red]"
        )
        raise typer.Exit(code=1)
    # Settable boolean features (the four live llm.* booleans + notify.*): one shared writer.
    if key in SETTABLE_FEATURE_KEYS:
        try:
            new_bool = _str_to_bool(value)
        except ValueError as exc:
            console.print(f"[red]invalid value for {key}: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        try:
            old_bool, new_bool = toggle_feature(settings, key, new_bool)
        except SecretInConfig as exc:
            console.print(
                f"[red]refusing to write: config.toml must not contain secrets; found "
                f"reserved key {exc.path!r}. Put credentials in the environment instead "
                f"(e.g. {LLM_API_KEY_ENV} or {WEBHOOK_URL_ENV}).[/red]"
            )
            raise typer.Exit(code=1) from exc
        console.print(f"{key}: {old_bool} → {new_bool}")
        return

    if key == "llm.max_calls_per_run":
        old = settings.llm.max_calls_per_run
        try:
            # `list[str]` is here for the list-valued lane keys in `_SCALAR_KEYS`.
            new: int | float | list[str] = int(value)
            LLMTier(**{**settings.llm.model_dump(), "max_calls_per_run": new})  # ge=1 check
        except (ValueError, ValidationError) as exc:
            console.print(f"[red]invalid value for {key}: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        raw.setdefault("llm", {})["max_calls_per_run"] = new
    elif key == "llm" or key.startswith("llm."):
        console.print(
            f"[red]{key!r} is not a toggle; edit config.toml directly "
            f"(provider/model/base_url).[/red]"
        )
        raise typer.Exit(code=1)
    elif key in _SCALAR_KEYS:
        caster, _e, _u = _SCALAR_KEYS[key]
        old = getattr(settings, key)
        try:
            new = caster(value)
            # construct Settings with the new value → the Field(ge/le) range check fires
            Settings(data_dir=settings.data_dir, config_dir=settings.config_dir, **{key: new})
        except (ValueError, ValidationError) as exc:
            console.print(f"[red]invalid value for {key}: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        raw[key] = new
    elif key.startswith("weights.") and key.split(".", 1)[1] in _WEIGHT_KEYS:
        from boardwatch.core.settings import RankWeights

        leaf = key.split(".", 1)[1]
        old = getattr(settings.weights, leaf)
        try:
            new = float(value)
            RankWeights(**{**settings.weights.model_dump(), leaf: new})  # [0,1] range check
        except (ValueError, ValidationError) as exc:
            console.print(f"[red]invalid value for {key}: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        raw.setdefault("weights", {})[leaf] = new
    else:
        console.print(f"[red]unknown key {key!r}[/red]")
        raise typer.Exit(code=1)

    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_bytes(tomli_w.dumps(raw).encode("utf-8"))  # round-trips unknown keys
    console.print(f"{key}: {old} → {new}")
    build_context(ctx.obj)  # ensure the data dir/schema exist (parity with other commands)
