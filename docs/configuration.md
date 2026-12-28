# Configuration

Boardwatch reads `config.toml` from its config directory. Use `boardwatch config
show` to see current values (and their defaults) and `boardwatch config set <key>
<value>` to change them. All keys are validated at both `set` time and load time;
out-of-range values are rejected with a clear error. Weights are read live on
every `top` run (no restart needed).

`config show` prints every key on this page with its value and, for most keys, its default, range
and when it takes effect. **An unknown key in `config.toml` is ignored silently**, so read any hand edit back
with `config show` — the file alone cannot tell a typo from success.

### Scanning and politeness

| Key | Type / Range | Default | What it controls | Takes effect |
|---|---|---|---|---|
| `per_host_delay_seconds` | float, ≥ 0.25 | 1.0 | Seconds between two requests to one host | next scan |
| `pace_from_request_start` | bool | `false` | `true` measures that delay between request starts (a true 1/delay ceiling); `false` measures it from the previous request's end | next scan |
| `retry_attempts` | int, 1–10 | 3 | Total attempts per request (1 = no retry) | next scan |
| `fetch_deadline_seconds` | float, > 0 | 240.0 | Wall-clock seconds one request may take, all attempts included | next scan |
| `scan_workers` | int, 1–32 | 4 | Boards fetched in parallel | next scan |
| `board_deadline_seconds` | float, > 0 | 600.0 | Wall-clock seconds one board may take before it is recorded failed | next scan |
| `detail_fetch_budget` | int, 1–10000 | 50 | Per-posting detail fetches per board per scan (providers whose list carries no body) | next scan |
| `listing_gate` | bool | `false` | Skip the detail fetch of a posting whose listing already fails the ranker's title and location vetoes. Anything the listing cannot state keeps the posting (D-663) | next scan |
| `validator_max_age_hours` | int, ≥ 1 | 24 | Hours after which a board's cached `ETag`/`Last-Modified` is dropped and the board refetched unconditionally | next scan |
| `head_scan_providers` | list of providers | `[]` | Providers whose boards list only what is new on most nights, with a full listing every `full_sweep_nights` (only a full listing closes postings). `smartrecruiters` (T348's `releasedAfter` window) and `workday` and `oraclehcm` (a head scan: newest pages until two in a row hold nothing new or fresh; a board whose last full listing was two or more date runs or a split, holds no open postings, or missed a night lists in full) are built. An armed board sends no `ETag` | next scan |
| `full_sweep_nights` | int, ≥ 1 | 7 | Nights between full listings of a board on a head-scan provider, staggered by board and listing cost | next scan |
| `busy_timeout_ms` | int | 5000 | SQLite busy timeout in milliseconds | next command |

### Ranking and the slate

| Key | Type / Range | Default | What it controls | Takes effect |
|---|---|---|---|---|
| `seen_ttl_days` | int, ≥ 1 | 7 | Days a surfaced-but-unbuilt lead stays suppressed | next top/run |
| `dormant_board_days` | int, ≥ 1 | 730 | Hold a job for review when it is older than this many days and its board has posted or changed nothing since. A job with no date is never held, and neither is an old job on a board that still posts | next top/run |
| `slate_ceiling` | int, ≥ 0 | 0 (exactly `--top`) | Most leads one run may deliver. The slate grows past `--top` only by tier 0–1 leads (entry-marked software titles for an entry-band profile, and decided-eligible software leads); above `gate.depth` the gate judges up to this many leads per run. A full run fills the places still open after the judge with cleared jobs waiting below the cutoff whose page is open, at no judge cost | next run |
| `slate_direct_share` | float, 0.0–1.0 | 0.0 (off) | Share of each rank tier held for leads whose link goes straight to a form your fill tool handles (`auto_hosts` in `apply-routes.toml`). It only reorders within a tier: a shortage leaves the slots to other leads, and no verdict changes. Inert without `apply-routes.toml`. | next run |
| `location_filter_mode` | `soft` \| `hard` | `soft` | `soft` ranks by location only; `hard` vetoes a mismatch | next top |
| `zero_skill_coverage_prior` | float, [0, 1] | 0.50 | Score given when a posting lists no detectable skills | next top |
| `recency_half_life_days` | float | 14.0 | Days at which the recency score halves | next top |
| `weights.skill_coverage` | float, [0, 1] | 0.50 | Weight of skill coverage in the score | next top |
| `weights.title_match` | float, [0, 1] | 0.25 | Weight of the fuzzy title match | next top |
| `weights.recency` | float, [0, 1] | 0.15 | Weight of recency | next top |
| `weights.location_fit` | float, [0, 1] | 0.10 | Weight of location fit | next top |

### Runs, liveness and the death probe

These govern `boardwatch run`; [the unattended run guide](unattended-run.md) explains how to size
the two death-probe budgets.

| Key | Type / Range | Default | What it controls | Takes effect |
|---|---|---|---|---|
| `reap_stale_after_hours` | int, ≥ 1 | 24 | Age at which an unfinished run row is treated as crashed | next run |
| `follow_board_moves` | bool | `false` | After three consecutive pipeline scans return a board-level 404, follow a same-handle board on another provider if it probes OK, or unwatch the dead board if that handle is already watched elsewhere. Each change carries an undo command in both reports | next run with scan |
| `death_probe_budget` | int, ≥ 0 | 50 | Liveness probes per run against postings no board scan enumerates (0 disarms it) | next run |
| `death_probe_company_budget` | int, ≥ 0 | 100 | List-endpoint reads per run, one per company, for providers that publish a whole board (Ashby, Greenhouse, Lever); 0 disarms that half | next run |
| `death_probe_ttl_hours` | int, ≥ 1 | 20 | Hours before such a posting may be probed again | next run |
| `death_probe_last_hosts` | list of hosts | `[]` | Hosts whose postings the death probe asks only after every other due posting, and never in its reserved slots. Name them as the run funnel's `death_probe.cost` table does (`www.indeed.com`); list a host whose answers have closed nothing | next run |
| `form_question_fetch_budget` | int, ≥ 0 | 100 | Greenhouse application forms fetched per queue sync, looking for a citizenship or export-control hard stop the job description never states (0 disarms it) | next run |

### Discovery lanes

Every lane is off until you name it in `lanes_enabled`. Read the README's
[Responsible use](https://github.com/mit112/boardwatch#responsible-use--legality) section before
enabling one: the lanes are held to a different standard than the ATS boards.

| Key | Type / Range | Default | What it controls | Takes effect |
|---|---|---|---|---|
| `lanes_enabled` | comma-separated names | empty | Which lanes run: `linkedin`, `indeed`, `hiringcafe`, `jsonld`, `jobapps`; `config set` refuses any other name. Blank disarms every lane | next run |
| `lane_search_hubs` | JSON array | empty | LinkedIn search hubs, e.g. `'["Austin, TX", "Boston, MA"]'`; blank disables hub nets | next run |
| `lane_github_lists` | comma-separated `owner/repo` | empty | Public GitHub job lists to read, e.g. `SimplifyJobs/New-Grad-Positions`; blank reads none | next run |
| `lane_new_companies_per_run` | int, ≥ 0 | 10 | Companies one lane may add per run (already-known ones are free) | next run |
| `lane_new_companies_per_run_overrides` | table of lane name → int ≥ 0 or `"unlimited"` | `jobapps` and `hiringcafe` unlimited | Per-lane replacements for `lane_new_companies_per_run`; an `"indeed.tier1"` key bounds the Indeed lane's tier-1 admissions separately, and a `"linkedin.tier1"` key does it for top employers in the LinkedIn lane. Hand-edit only; `config show` prints it | next run |
| `lane_posting_budget` | int, ≥ 1 | 60 | Job-description requests one lane may make per run (to switch a lane off, leave it out of `lanes_enabled`) | next run |
| `lane_search_pages` | int, ≥ 1 | 1 | Search pages one lane requests per facet | next run |
| `lane_hub_combos_per_run` | int, ≥ 0 | 12 | LinkedIn term/hub combinations searched per run | next run |
| `lane_company_combos_per_run` | int, ≥ 0 | 0 (off) | Per-company LinkedIn searches per run. Each asks your first target title at one watched company and takes a slot from `lane_new_companies_per_run` | next run |
| `lane_hub_distance_miles` | int, ≥ 0 | 25 | LinkedIn hub search radius in miles | next run |
| `indeed_search_pages` | int, ≥ 1 | 1 | Search pages the `indeed` lane requests per facet | next run |
| `indeed_results_per_page` | int, 1–100 | 100 | Hits the `indeed` lane asks for per search page | next run |
| `jobapps_discovery_dir` | absolute path | unset | The discovery output folder of a separate job-apps tool, read by the `jobapps` lane (which reports an error without it) | next run |
| `jobapps_queue_dir` | absolute path | unset | That tool's promoted queue, read in addition to `jobapps_discovery_dir` | next run |

## `[notify]`

Delivery channels for `boardwatch notify`. Both flags are off by default; enabling one is
an explicit opt-in to outbound delivery.

| Key | Type / Range | Default | Takes effect |
|---|---|---|---|
| `notify.desktop_enabled` | bool | `false` | next notify |
| `notify.webhook_enabled` | bool | `false` | next notify |

The webhook URL is not a config key — it is a secret and is read only from the
environment:

    export BOARDWATCH_NOTIFY_WEBHOOK_URL=...

One payload works for Slack incoming webhooks, Discord webhooks, and generic/structured
consumers. Like the LLM API key below, this URL is never stored in `config.toml`.

A second env-only URL is the unattended run's dead-man's-switch: a successful `boardwatch run`
pings it, so an external monitor can alert when a scheduled run never happens (see
[the unattended run guide](unattended-run.md)). Presence-gated, off unless set:

    export BOARDWATCH_HEARTBEAT_URL=https://hc-ping.com/<your-check-uuid>

A third carries the opposite half: a run that succeeded while degraded still pings the heartbeat,
so `boardwatch run` also POSTs its end-of-run alerts to `BOARDWATCH_ALERT_URL` when that is set —
any endpoint that accepts a text body, such as a healthchecks.io `/fail` URL. Only those alerts
are sent, never the routine per-board or per-lead errors a normal run also logs. Presence-gated
too, and a failed post never fails the run.

## `[gate]`

The headless final-eligibility judge that runs inside `boardwatch run` between ranking and
tailoring. It calls the `claude` CLI under your Claude account, or `codex exec` under your
existing ChatGPT login when `gate.model` starts with `codex:`. The selected CLI must be on your `PATH`, and
[SECURITY.md](../SECURITY.md) lists what each call sends. Off by default; arming it is a hand edit of
`config.toml` (`config set` refuses `gate.*` keys and there is no toggle), and it spends the selected account's
usage on every run while on. Every seam around the call fails open: a missing binary, a
timeout, a non-zero exit or an unreadable response drops that batch's verdicts, never a lead.
`boardwatch config show` prints every `gate.*` key — read them back there after any edit, because
an unknown key under `[gate]` is ignored silently, so the file alone cannot tell a typo from
success.

| Key | Type / Range | Default | What it controls | Takes effect |
|---|---|---|---|---|
| `gate.enabled` | bool | `false` | Arms the judge | next run |
| `gate.claude_config_dir` | absolute path (`~` is not expanded) | unset | `CLAUDE_CONFIG_DIR` for the headless call, i.e. which Claude account it uses | next run |
| `gate.model` | string, a Claude alias or `codex:<model>` | `sonnet` | The CLI and model the judge runs on; the full string keys its cached verdicts | next run |
| `gate.batch_size` | int, ≥ 1 | 13 | Leads per call | next run |
| `gate.call_timeout_s` | int, ≥ 1 | 300 | Seconds per call | next run |
| `gate.limit_wait_s` | int, ≥ 0 | 0 (never wait) | The most seconds one full run spends, in total, waiting for the judge's usage limit to lift: a call refused with status 429 is asked again every 300 seconds. When the time is used up the batch fails open as before. A daytime (`fresh_hours`) pass never waits. Claude CLI judge only | next run |
| `gate.effort` | `low` \| `medium` \| `high` \| `xhigh` \| `max` | unset | The call's `--effort`; unset passes no flag, so the CLI default applies | next run |
| `gate.depth` | int, ≥ 0 | 0 | Leads judged, counted against `--top` delivered; 0 = only the shortlist | next run |
| `gate.refresh_budget` | int, ≥ 0 | 0 (off) | Standing-queue and apply-by-hand leads re-judged per run when their reading is missing or stale | next run |
| `gate.backlog_budget` | int, ≥ 0 | 0 (off) | Unjudged in-field postings below the judged slate sent to the judge per run | next run |
| `gate.value_model_min_readings` | int, ≥ 1 | 1000 | Readings the judge must already hold under its current identity before the value model trains on them; below it there is no model, and the backlog keeps its existing order | next run |
| `gate.backlog_value_order` | bool | `false` | Send the backlog by the value model's P(good): postings a judge ever read eligible first, then a random exploration share, then the rest by P(good); off, newest first | next run |
| `gate.backlog_exploration_share` | float, 0–1 | 0.15 | Share of the backlog budget, after the ever-eligible postings, drawn at random as the value order's control; read only while `backlog_value_order` is on | next run |
| `gate.seniority_hold` | bool | `false` | Hold a lead for review when the judge reads its body as above your target band; off, the reading is still recorded. On, the shortlist also takes jobs the judge already cleared first and above-band ones last, inside each rank tier. An ad that itself says it takes a starter (a plain new-grad title, "0 to 4 years") is not held, for a target band of `entry` | next run |
| `gate.second_read` | bool | `false` | Ask the judge a second, narrower question about each lead whose level it read as unclear: does the ad require a specialist, an experienced engineer, or is it no opening at all? A "no" that quotes the ad is held as `gate.seniority_hold` holds one. Asked once per ad, only for a target band of `entry`; about one more call for every three batches | next run |
| `gate.unwanted_work` | list of strings | `[]` | Kinds of work you do not want, one plain phrase each ("security work: penetration testing or building the security controls"). The second read then also asks whether the ad's daily work is one of them, whatever its title says, and asks it of the leads whose level read as fitting too: about one more call for every batch. Such a lead is held for review even when its ad takes beginners. Read only while `gate.second_read` is on | next run |

For example, `model = "codex:gpt-6.1-sol"` and `effort = "high"` use that model through
Codex without an API key. Log in with `codex login` beforehand. This requires a Codex CLI
supporting `exec --ignore-user-config --ignore-rules --ephemeral` and the isolation settings
used by the adapter (verified with 0.160.1). `claude_config_dir` is ignored for Codex.
The Codex judge uses a fresh temporary working directory with project instructions, skills,
memories, plugins, hooks, shell tools and web search disabled. A response that uses a tool,
reports an error or never completes fails open. The existing verdict schema and evidence
validation apply unchanged. Validate a model against hard cases before using its verdicts.
Changing the model makes previous-model readings stale; existing refresh/backlog budgets
bound subsequent re-judging. It does not rewrite stored verdicts or reopen built leads.

## Résumé tailoring

`boardwatch tailor` introduces no new config keys. It follows the same `config_dir` /
`data_dir` conventions as everything else:

| Path | Purpose |
|---|---|
| `{config_dir}/resume.yaml` | Your authored, structured résumé (written by `tailor init`, read by `tailor validate`/`tailor run`). |
| `{data_dir}/tailored/` | Output directory for rendered LaTeX source and its compiled PDF, one `<posting_id>/<Your Name>_<Company>_<Role>.{tex,pdf}` pair per posting, so two same-titled postings at one employer never share a file. The untailored-master safety net and the Tier B render take a `_untailored` / `_llm` suffix so all three stay apart. |

### Tier B (opt-in LLM rewording)

`tailor run --tier-b` adds exactly one new key, `llm.resume_tailoring`, as a second gate
alongside `llm.enabled` on the existing `[llm]` block below — it does not introduce a new
config section, a new secret, or a separate credential/endpoint. Everything else it needs
(`enabled`, `provider`, `model`, `base_url`, `max_calls_per_run`, `BOARDWATCH_LLM_API_KEY`)
is the same `[llm]` block already used by the opt-in LLM eligibility-extraction tier.

| Key | Type / Range | Default | Takes effect |
|---|---|---|---|
| `llm.resume_tailoring` | bool | `false` | next `tailor run --tier-b` |
| `llm.resume_tailoring_via_agent` | bool | `false` | next `tailor rewrite request`/`screen`/`apply` |

Both flags are settable via `boardwatch config set` or interactively via `boardwatch
settings toggle` (see [Settings menu](#settings-menu) below) — `config set llm.*` is no
longer reserved for these four booleans. `provider`, `model`, and `base_url` are a
different matter: they still require a hand-edit to `{config_dir}/config.toml`:

```bash
boardwatch config set llm.enabled true
boardwatch config set llm.resume_tailoring true
```

```toml
# config.toml — provider/model/base_url are hand-edit only
[llm]
provider = "anthropic"
model = "claude-..."
```

`--tier-b` requires both `llm.enabled` and `llm.resume_tailoring` to be `true`, plus a
resolvable `BOARDWATCH_LLM_API_KEY`; missing any of them exits 1 before writing anything
rather than silently falling back to Tier A for the whole run. (A per-bullet fallback to
Tier A text is a different, expected thing — see [tailoring](tailoring.md#tier-b-opt-in-llm).)

**Tier B agent lane (no API key).** `llm.resume_tailoring_via_agent` gates a separate,
subscription-driven Tier B lane — the three-command `tailor rewrite request` /
`screen` / `apply` handshake driven by the `tailor-rewrite` boardwatch skill, where
Claude Code itself proposes and judges rewrites instead of a metered API provider (see
[tailoring](tailoring.md#tier-b-without-an-api-key-agent-lane) for the full flow).
Unlike `--tier-b`, this gate is checked **alone** — it needs neither `llm.enabled` nor
`BOARDWATCH_LLM_API_KEY`, because boardwatch never makes an LLM call itself in this
lane:

```toml
[llm]
resume_tailoring_via_agent = true
```

Each of the three `tailor rewrite` commands checks this flag before touching the data
directory and exits 1 if it's unset. The `llm.max_calls_per_run` budget still applies
internally, but it's **advisory** in this lane, not a hard spend limit: subscription
calls aren't API-metered, so it's sized wide enough to never truncate a legitimate run
and acts only as a soft cap on how many bullets get proposed and judged in one pass.

**`max_calls_per_run` in a Tier B context.** Tier B spends 2 calls per surviving bullet
(one to propose a rewrite, one for the entailment judge) against `llm.max_calls_per_run` —
default 50, so about 25 bullets per run before the rest fall back with
`drop_reason: "budget"`. Despite the name, this is **not a shared pool**: the number is a
ceiling applied *separately* to each **résumé** in the tailor lane and to each **invocation**
of the eligibility LLM lane, so the two never draw the same calls down and a single
`boardwatch` invocation can legitimately spend more than 50 in total. The budget is
consumed even on a cache hit (a deliberate choice, so behaviour stays deterministic across
runs), which means re-running the same posting does **not** extend it; raise
`llm.max_calls_per_run` in `config.toml` if a résumé's bullet count routinely exceeds it.

## Career-profile bundle

`boardwatch profile-bundle` introduces no config keys either. Its root is resolved at the
command boundary from `config_dir`, with a per-invocation override:

| Path | Purpose |
|---|---|
| `{config_dir}/career-profile/` | The bundle root — revisions, drafts, evidence blobs, approval stamps. Default for every `profile-bundle` command. |
| `{config_dir}/career-profile/local-sources.yaml` | Machine-local map of logical source IDs to absolute roots. Root-only: excluded from every revision, from both digests, and from every export. |

`--bundle PATH` overrides the root on any `profile-bundle` command. The path is machine-local
and deliberately **not** a `Settings` field: it does not participate in lead selection and does
not change `policy_version`, so relocating a bundle (an encrypted backup volume, say) needs no
config change — just `--bundle`.

`config_dir` itself follows the usual resolution, `BOARDWATCH_CONFIG_DIR` then the platform
config directory, so the macOS default root is `~/Library/Application Support/boardwatch/career-profile/`.

The bundle is separate from `{config_dir}/resume.yaml` and does not feed it. `boardwatch tailor`
reads `resume.yaml` unless `--resume` names another file, and a run renders from the bundle only
with `run --project`, through [projection](projection-rendering.md). See
[the authoring guide](profile-bundle-authoring.md) for the format, the exit contract, and recovery.

## Level-aware gating

Only a confident hit hides a posting. A title carrying a level token boardwatch cannot resolve —
and most bare `L2`/`T3` tokens are not levels at all, but OSI layers, support tiers or facility
codes — is **abstained**: passed through, and counted under the table so you can see the gate's
blind spot rather than inherit it silently. To resolve levels for a company you watch, bind it to one
of the shipped company-free rung ladders in `{config_dir}/leveling-bindings.yaml`:

```yaml
bindings:
  - provider: workday
    slug: example.wd1.myworkdayjobs.com/example/careers
    scheme: ic_1_to_7
```

The schemes themselves ship with boardwatch and name no companies — which company uses which ladder
is yours to declare, exactly like your board list. With no bindings file, every level token abstains,
which is the honest default.

Some employers say in the job text how many of their jobs one person may apply to. boardwatch reads that limit by itself and
holds the extra leads. When one employer posts under several names and the text says the limit covers all of them, list the
names together in `{config_dir}/employer-groups.yaml`:

```yaml
example_group:
  - Example Inc
  - Example Labs
```

Each group is counted as one employer. Without the file, every company name is counted on its own.

A group may also state two things no job text does. Write it as a mapping with `names` and either or both of `period` and
`active`:

```yaml
example_group:
  names: [Example Inc, Example Labs]
  period: {from: 2027-01-01, to: 2027-06-30}
  active: {limit: 10, open: 4, seen: 2027-01-15}
```

- `period` is for a limit a job text states without saying when it starts again. From `from` to `to`, both days included,
  only applications you sent from `from` on use a place. After `to`, only those sent after `to` do. A period the job text
  states itself ("in 30 days") still applies, whichever starts later.
- `active` is for an employer that lets you keep only so many applications open. `limit` is that number and `open` is what
  the employer's own page showed on the day `seen`. Applications you record after that day add to it until you mark them
  rejected or withdrawn. It holds every lead of the group past the free places, whether or not the job text states a limit.
  `open` and each recorded application stop counting after 90 days, so update both values when you look at that page again.

A mistake in the file (an unknown key, a wrong date or number) makes boardwatch ignore the whole file and say why.

A bound company's bare trailing number ("Software Engineer 5", "Software Engineer 5 - Payments", but not "Software Engineer, Python 3") is read
through its scheme too. For an unbound company it is ignored, so a title like "Engineer 2" is neither
abstained nor read as a level.

`boardwatch eligibility leveling` proposes bindings from the judge's own `seniority_fit` answers: per board and
trailing level token, the shipped scheme that agrees with the judge for every token the board shows, as a block
to review and paste. A board no scheme agrees with is listed as unmatched and never forced. It needs a target
band other than `any` and the gate judge's readings, opens the store read-only and writes nothing.

## Apply routes

`<config_dir>/apply-routes.toml` sorts the Jobs page by how each job gets applied to. It is optional and has no
`config set` key: the lists describe your own fill tool, so the repository ships none of them. A misspelled key is
reported on the page rather than ignored.

```toml
# Hosts whose forms your tool fills. A listed host also covers its subdomains.
auto_hosts = ["jobs.ashbyhq.com", "job-boards.greenhouse.io"]
# Hosts in front of the employer's form: job boards, aggregators, link shorteners.
unresolved_hosts = ["linkedin.com", "indeed.com", "lnkd.in"]
# URL fragments with the same meaning on any other host.
unresolved_url_markers = ["gh_jid="]
# The unresolved hosts with a fillable form of their own, used when no employer link exists.
native_fill_hosts = ["linkedin.com"]
# Hosts whose application sits behind an account wall (a Workday tenant, a talent portal, an
# employer careers site). They apply by hand like any other by-hand host; listing one also gives
# the row a reason: "needs an account on <host>". A host listed here must not also be in
# auto_hosts or unresolved_hosts (that includes a subdomain of one), or the file is refused.
account_wall_hosts = ["example.wd5.myworkdayjobs.com"]
# Hosts whose leads go last: after every other lead of their rank tier on the queue page, and on the
# slate after every other lead of the tier that the judge read the same way. For a board whose own
# form you can only fill one job at a time. Once a lead's link moves to the employer's site, it is
# ranked like any other.
last_hosts = ["jobs.example-board.com"]
# JSON files of link checks: {"<posting_id>": {"company_status": "..."}}. On Windows, quote a path with
# single quotes ('D:\boardwatch\link_checks.json'): inside double quotes a backslash starts an escape.
link_ledgers = ["/path/to/link_checks.json"]
# The company_status values meaning the check finished and found no employer link.
no_employer_statuses = ["none"]
```

| The apply link | List |
|---|---|
| On an `account_wall_hosts` host | Apply by hand, with the reason `needs an account on <host>` |
| On an `auto_hosts` host | Auto-apply |
| On an `unresolved_hosts` host, with no finished check | Link not resolved |
| On an `unresolved_hosts` host, check found no employer link | Auto-apply on a `native_fill_hosts` host, otherwise Apply by hand |
| Carries an `unresolved_url_markers` fragment, with no finished check | Link not resolved |
| Carries an `unresolved_url_markers` fragment, check found no employer link | Apply by hand |
| Missing or unreadable | Link not resolved |
| Anything else | Apply by hand |

The `account_wall_hosts` row answers before every other row in the table above, because a wall is a
property of the employer's form rather than of the link check: a walled host with an unresolved
`gh_jid=` fragment is still by hand. A host you list in `account_wall_hosts` and also in `auto_hosts`
or `unresolved_hosts` (including a subdomain of the other list's entry) is refused at load, naming the
host: the wall answers first, so the other entry would be dead config, and for an `auto_hosts` overlap
the slate's direct share would still count the lead as a direct auto.

A job you moved to Apply by hand stays there whatever its link. An unreadable ledger leaves its jobs under Link not
resolved, and the page names the file. Do not list a closed posting in `no_employer_statuses`: use a separate status
and close the posting, or it will be offered as fillable. The file is read on every queue request, so edits apply on
the next reload.

## Job tiers

For a profile that targets entry-level jobs, every job you apply to by hand has a tier on the Jobs page. A tier only sorts your day: it
changes no verdict, no list and no run.

| Tier | What is in it |
|---|---|
| **Gold** | A new-grad job in the ad's own words, at a top employer, cleared by the gate judge, and at most 14 days old. Not one that asks for a year of work, unless it plainly says new grad or 0 years. An ad with no date counts from the day it was found. |
| **Silver** | A gold job that got older; a new-grad job at another company that has filed for computing visas (at any other company, if you need no sponsorship); a top employer's job that states no level, or asks for about a year of experience (listed right after gold), up to 30 days old. |
| **Bronze** | Everything else, with the reason: no visa record, a level of 2 or higher in the title, not read by the judge yet, a reading that speaks against it, or an ad of the employer's own that does. |
| **Staffing** | A staffing or consulting firm's job, whatever else it has. |

A top employer has at least 100 computing visa filings in `sponsors.json`, or stands on your own list. So does a staffing firm its filings do not show.
Both lists are optional, in `<config_dir>/job-tiers.toml`:

```toml
# The name as the job shows it. Case, punctuation and "Inc." do not matter.
top_employers = ["Example Corporation"]
staffing_firms = ["Example Staffing"]
```

An employer whose jobs stand on another employer's board can be joined to it. A job that an aggregator brings is then held against the employer's own ad
of the same title, and is neither gold nor silver while every copy of that ad is rejected:

```toml
[boards]
"Example Cloud Services" = "Example Corporation"  # the name on the ad = the name on the board
```

A name on a list outranks the filings, and one name cannot be on both. A misspelled key or an unreadable file is reported on the page, and
then neither list is used. The file is read on every queue request, so edits apply on the next reload.

## Settings menu

`boardwatch settings` is a read-only view of every opt-in feature (the `[llm]` and
`[notify]` booleans): its current state (ON/OFF), what it does, and what it sends
anywhere it leaves your machine. It also prints an always-on block — `scan` connects
over HTTPS to each ATS host you watch; that's core function, not a toggle — and secret
status as `set`/`unset` for `BOARDWATCH_LLM_API_KEY` and `BOARDWATCH_NOTIFY_WEBHOOK_URL`,
never the value itself. For numeric tuning (politeness, ranking weights,
`llm.max_calls_per_run`), it points you to `boardwatch config`.

`boardwatch settings toggle` is the same view, made interactive: pick a listed number to
flip that feature on/off (blank to quit), and the menu re-renders after each flip so you
can see the new state before quitting. It shares the exact same writer as `boardwatch
config set` — same validation, same refusal if `config.toml` already contains a secret —
so there is no separate code path between the two surfaces.

The four `llm.*` booleans are settable through either surface:

| Key | Type / Range | Default | Takes effect |
|---|---|---|---|
| `llm.enabled` | bool | `false` | next relevant run |
| `llm.eligibility_extraction` | bool | `false` | next relevant run |
| `llm.resume_tailoring` | bool | `false` | next `tailor run --tier-b` |
| `llm.resume_tailoring_via_agent` | bool | `false` | next `tailor rewrite` |

`notify.desktop_enabled`/`notify.webhook_enabled` (see [`[notify]`](#notify) above) are
also settable through both surfaces. `llm.max_calls_per_run` is settable via
`boardwatch config set` **only** — `settings toggle` is a numbered on/off flipper over
the six boolean features above and does not handle scalar keys. `llm.provider`,
`llm.model`, and `llm.base_url` remain **hand-edit only** in `config.toml` — `config
set` and `settings toggle` both refuse them by design, since they aren't booleans with
an on/off state.

**Prerequisites, correctly stated.** Turning on `llm.resume_tailoring_via_agent` does
**not** require `llm.enabled` or an API key — it's a separate, subscription-driven lane
where Claude Code itself proposes and judges the rewrite (see
[tailoring](tailoring.md#tier-b-without-an-api-key-agent-lane)). The two API lanes,
`llm.eligibility_extraction` and `llm.resume_tailoring`, do require `llm.enabled` **and**
a resolvable `BOARDWATCH_LLM_API_KEY` **and** `llm.model`. `boardwatch settings` shows
any unmet prerequisite next to a feature that's ON but can't actually run yet.

## Secrets

By default boardwatch uses no credentials, so `config.toml` never contains secrets and
there is nothing to leak. The opt-in LLM tier reads its API key only from the
environment:

    export BOARDWATCH_LLM_API_KEY=...

Secrets are never stored in `config.toml`, and `boardwatch config show` never prints a key
value (it shows only whether one is set). `boardwatch config set` refuses to write a
reserved secret key into `config.toml`. A persistent-secret file at
`{config_dir}/secrets.toml` is reserved for a future release and is not read yet.
