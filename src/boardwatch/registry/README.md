# Registry catalog

`src/boardwatch/registry/companies.yaml` is a bundled YAML catalog of public
company job boards supported by boardwatch. It ships **inside the wheel** so the
tool can operate without network bootstrapping.

## Catalog schema

Every entry carries exactly four fields (`name`, `provider`, `slug`, `tags`);
no health data lives in the YAML; `last_health` / `last_ok_at` are written
exclusively by `doctor` to the user's local DB (§2.2, D27).

```yaml
companies:
  - name: Example Corp
    provider: greenhouse       # any provider registered in providers/registry.py
    slug: example              # the board's identifier on the provider's API
    tags: [starter]            # reserved: "starter" marks the starter set
```

> **`extra="forbid"` is enforced at load time**: any undefined field (e.g. a
> stray `url` or `notes` key) causes a `CatalogError` naming the offending
> entry.

## Starter-set selection rule

15 of the 37 catalog entries are tagged `starter`. This subset must
satisfy **four cumulative criteria** (from Issue #19):

1. **Stability**: the board was live-verified OK in **two attended checks ≥ 7
   days apart** (dates recorded per-entry in the M4 PR body, not in the YAML).
2. **Workload budget**: the entire starter set's cold scan → extract → rank
   completes in **≤ 480 s on the slowest CI OS** (≥ 20 % headroom under 600 s),
   validated by the Task 25 gate.
3. **Provider diversity**: every provider in the starter set (Greenhouse, Lever and Ashby)
   has ≥ 2 entries in it. Lowered from 3 on 2026-11-30 (D-721): Mistral AI moved from Lever to Ashby, the
   Lever entries left untagged would each need two live checks a week apart and a sign-off, and two Lever
   boards already show a first-run user how Lever boards behave.
4. **Recognizability**: explicit sign-off from the project owner (Mit) that
   the set provides a useful breadth-vs-cost trade-off per the §2.1 framing.
   US-company skew is acknowledged as an inherent limitation of an
   English-language, US-based maintainer's reach; the `companies add <url>`
   command offsets it by letting any user add their own boards.

Per-board posting counts are recorded as evidence but are **not** a selection
gate; a small board that is stable, recognisable, and budget-compliant is
valid.

## The probed board catalog

`catalog.json.gz` sits beside `companies.yaml` and is separate from it: thousands of live boards a search can
reach, never starter entries, built by the maintainer tool `tools/registry_catalog.py` before a release (T392).
Each board has `name`, `provider`, `slug`, `postings` (open postings when probed) and `checked` (the probe date).
The file carries `generated_at`, `source` and `source_sha256`.

- **Source.** The board list comes from [open-jobs](https://github.com/elliottdehn/open-jobs) (elliottdehn),
  whose `slugs.json` is dedicated to the public domain under CC0 1.0. CC0 asks for nothing; this line is a thank
  you. The tool pins the list's commit and sha256. It reads Greenhouse, Workable, Ashby, Lever, SmartRecruiters and
  Jibe slugs directly, and expands each Eightfold tenant to `<tenant>.eightfold.ai`.
- **What the probe confirms.** Every board was asked through boardwatch's own provider and polite fetcher, and is
  kept only if it listed at least one posting and its own ATS states the employer's name. Ashby, Lever and Eightfold
  use the board page's title after verifying its URL and its connection to the employer's slug. Jibe uses the
  hiring organization stated on its postings. A
  board is its provider and its slug in any case, so a board appears once. A board with no stated name is left out,
  never named after its slug: `companies add` stores this name, and a wrong one merges two employers' postings.
- **What it does not confirm.** open-jobs found these boards by crawling, and a live board is not proof it is the
  organisation you think it is. As openroles (aranculleton) warns, a guessed board can be another organisation's.
  A search shows the provider, the slug and the posting count so you can confirm before you watch a board.
- **Not used:** datascry/openroles' board data, which is CC BY-SA 4.0; its share-alike term rules it out for
  bundled data.

## Contribution

The catalog is maintained via PR (same as code). To suggest an addition or
correction:

1. **Check** the board is publicly reachable (HTTP 200, valid JSON/XML per the
   provider's API).
2. **Add** a `name` / `provider` / `slug` entry to `companies.yaml`.
3. **Run** `make check` to confirm the YAML loads and validates.
4. **Open a PR** with the rationale: stable board URL, provider, and any note
   on recognisability.

See [CONTRIBUTING.md](../../../CONTRIBUTING.md) for the general contribution
workflow.

## Maintenance loop

A scheduled GitHub Actions workflow (`registry-health.yml`) runs every Monday
at 07:00 UTC and probes every catalog entry with politeness defaults.  The
run produces a per-entry Markdown summary table.  Any entry that returns
**dead**, **error**, or **unreachable** fails the workflow. The step log
names every entry that is not ok (the full table is on the run's summary
tab), and a `registry-watch` job opens one GitHub issue while the check
fails and closes it when the check passes again.

DEAD entries trigger a removal PR per the §6.5 triage rule (a single board
that has been dead across two consecutive weekly runs is removed from the
catalog).
