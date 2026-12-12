# Contributing

Dev setup: install [uv](https://docs.astral.sh/uv/), then `uv sync` and
`uv run pre-commit install`. `make check` (generalization + index-check + ruff + mypy --strict + the React
suite + pytest) must be green before every PR — the React suite needs node, which `make check` installs
into `web/node_modules` on first run; CI runs the same commands: pull requests run the test suite on ubuntu with
Python 3.11-3.13, plus gitleaks, perf, a dedicated generalization job, a web-bundle job and a web-e2e job;
pushes to `main` additionally run the test matrix on macOS, and Windows runs nightly and on
demand. The web-bundle job also runs ESLint, which `make check` does not, so after changing
anything under `web/` run `cd web && npm run lint && npm run typecheck`, then `make web`, and
commit the rebuilt bundle with your change.

The web-e2e job drives the committed bundle in a headless browser. `make check` does not run it; run it
locally with `make web-e2e`, after `cd web && npx playwright install chromium-headless-shell` once.

## What must never enter this repo

This project is a general-purpose tool. Some of it grew out of a private, single-user
job-search setup, so there is a standing rule about what does not come along.

Never commit:

- **Personal career data.** Resume or CV text, work history, cover letters, EEO or
  work-authorization answers.
- **Personal targeting lists.** A private list of companies, recruiters or contacts.
- **Personal preference defaults.** One person's job titles, locations, salary floor or
  filters, shipped as the default for everybody.
- **Personal identifiers.** Home-directory paths, email addresses, phone numbers,
  profile URLs.

Curated generic content is welcome. The tech taxonomy and the public starter registry are
both good examples. The question that separates them:

> Does this content describe **the world**, or **one user's situation and preferences**?

A list of public company job boards describes the world. A list of the companies you
personally want to work at describes you.

These checks catch identifier shapes, new data files and changed defaults, so those cannot
land unnoticed. They do not and cannot catch personal values written into Python source or
prose; code review is the control there. For a legitimate block, add a reviewed entry to
`tools/generalization/allowlists.py` for the shape and inventory rules, or a reviewed update
to `tools/generalization/snapshots.py` for the pinned defaults. For the fixture rules
(R13/R14/R15), the remedy is `python -m tools.fixture_refresh` — `--check` to see what drifted,
`--record` to re-pin a reviewed fixture README, and `--extend <provider> --days N --reason "…"`
to accept an overdue capture review when you cannot reach the live API. It will not re-record
the corpus row count; that one is a deliberate hand edit. The collection-defaults rule
has no opt-out by design, so the remedy there is to restructure the value. Weakening or
removing a check is a security-sensitive change and will be reviewed as one.

All changes land via PR — `main` is branch-protected. One issue per PR.

The bundled registry catalog (company boards) has its own bar — see
[`src/boardwatch/registry/README.md`](src/boardwatch/registry/README.md).

## Contributing a board

Adding a public company board to the bundled registry is the smallest useful contribution.
The registry (`src/boardwatch/registry/companies.yaml`) is a plain YAML catalog; a board on any
[supported provider](docs/provider-matrix.md) is a few lines.

1. **Confirm the board is public and reachable.** Let boardwatch probe it for you:

   ```
   boardwatch companies add <board-url-or-provider:slug> --verify
   ```

   `--verify` skips a board it cannot confirm, so a reachable one is real. (Two caveats, both in
   the [provider matrix](docs/provider-matrix.md): a SmartRecruiters board cannot be
   distinguished from a typo, and a mistyped Oracle HCM site answers with a real but different
   board, so check that the postings it returns are the employer's.) This only proves
   reachability; it does not edit the catalog.

2. **Add the entry.** Append to `companies.yaml` following the schema and rules in the
   [registry README](src/boardwatch/registry/README.md) — exactly `name`, `provider`, `slug`,
   `tags`. Do **not** add a `starter` tag; the starter set has its own owner-signed-off bar.

3. **Run the one narrow local check** before the full gate:

   ```
   uv run pytest tests/unit/test_registry.py --no-cov -n 0 -q
   ```

   It loads and validates the whole catalog — an unknown provider, a duplicate slug, or a stray
   field fails here, naming the offending entry. It is fast (well under a second) and needs no
   network.

4. **Run the full gate and open the PR.** `make check` is still the merge gate (it runs the
   generalization, index, ruff, mypy, and full pytest checks that CI also runs); the narrow check
   in step 3 is only to catch the common mistake early. One board per PR keeps review simple.

Not sure which provider a board is on, or want a provider boardwatch does not support yet? Open
an [issue](https://github.com/mit112/boardwatch/issues/new/choose) with the board or provider
template before a PR.
