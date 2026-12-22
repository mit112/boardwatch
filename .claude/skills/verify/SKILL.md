---
name: verify
description: Run and drive the boardwatch web viewer (the real built bundle, served by the real Python server) against a synthetic isolated store. Use to verify any change under web/ or src/boardwatch/delivery/.
---

The surface is `boardwatch web`: the committed bundle (`src/boardwatch/web/static/`) served by the loopback
server. Verify there, never on the owner's viewer (port 8799) or the live store.

**Never** touch the live store, port 8799, or `--port 0`; use a scratch dir and a fixed free port (8811).

**Start with the browser suite: `make web-e2e`.** It runs the committed bundle on the real server over a synthetic
store in headless Playwright (`web/e2e/*.spec.ts`: smoke; `jobs` for the Jobs screen, its writes, keys, sessions, form window, widths, theme and
motion, with shared helpers in `jobs.ts`; `pages` and `filtered` for the applied, rejected and runs pages), and CI runs it on every pull request. First use on a machine:
`cd web && npx playwright install chromium-headless-shell`. Add or extend a spec for the behaviour you changed. Drive
the server by hand (below) only to look at something no spec covers yet.

1. Rebuild only if `web/` changed: `cd web && npm run build` then
   `.venv/bin/python tests/unit/test_web_bundle_freshness.py` (node 20; the worktree needs `uv sync --frozen`).
2. Seed a store: `.venv/bin/python .claude/skills/verify/seed_store.py <scratch>/store`. It reuses the server test's
   helpers to make 9 leads (long title, no location, a `javascript:` apply URL, no résumé, review-lane, closed),
   two prior applications, run 1 (with a funnel) and run 2 (a manual re-render with NO funnel).
   The seed's funnel for run 1 is deliberately thin: the Runs page must say it "can't be drawn" and not throw. To
   see a funnel render, replace `out/2026-08-26/funnel-1.json` with a FULL-shape one (`FUNNELS` in
   `web/src/fixtures/runs.ts`).
3. Start it: `BOARDWATCH_CONFIG_DIR=<s>/config BOARDWATCH_DATA_DIR=<s>/data .venv/bin/boardwatch web --no-open
   --port 8811 --out-root <s>/out --queue-root <s>/queue`. The token is `<s>/config/web-token`; open
   `http://127.0.0.1:8811/#<token>`. Stop it by its pid, never `pkill -f`.
4. Drive with Playwright (`browser_run_code_unsafe` batches steps). The job on screen is the only `h1`; `[data-left]`
   says how many are left; `.acts` holds the buttons; "See all" lists the session (`.every`); `f` opens the filter
   sentence (`.say`, parts are `[data-slot]`); Set aside, Senior roles, Filtered out, Runs and Needs you are behind the
   header's More. Worth driving: `a` or "I applied" (next job, "applied today" moves, `GET /api/applied` shows the row);
   Undo (the job returns with focus on its title; status becomes `withdrawn`); a refused write via
   `page.route('**/api/queue/*/applied', r => r.abort())` (job stays, counts unchanged, error toast); two presses of `a` at
   once (one row); Apply on the `javascript:` lead, the second job ("This job has no link to a form", no new tab); Runs
   (404 for run 2 falls back to run 1 with a notice); widths 375 / 640x450 / 1280 / 2560 for horizontal overflow ("Up next"
   shows only on a full-width window); light and dark, and each company's own colour.
5. A route abort logs one expected console error; the Runs 404 logs another. Both are the probe, not a bug.

Gotchas: the page's own 404 for a funnel-less run is expected; `npx esbuild` (to dump a fixture to JSON) will
install esbuild into the npx cache; after a toast's Dismiss, focus lands on `main#view`.
