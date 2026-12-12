import { defineConfig, devices } from "@playwright/test";

/*
 * The browser suite: the COMMITTED bundle, served by the real Python server, over a synthetic store.
 * Run it with `make web-e2e`. It is not part of `make check`, which needs no browser; CI's `web-e2e`
 * job runs it on every pull request.
 *
 * `outputDir` sits under `node_modules/` on purpose. Anything else under `web/` is hashed as a build
 * input (tests/unit/test_web_bundle_freshness.py), so a failure trace left there would turn the
 * Python gate red.
 */
export default defineConfig({
  testDir: "./e2e",
  testMatch: "**/*.spec.ts",
  outputDir: "./node_modules/.cache/playwright",
  fullyParallel: true,
  // No retries: a flow that passes on the second try is a defect here or in the app, not a pass.
  retries: 0,
  reporter: "list",
  use: { trace: "retain-on-failure", locale: "en-US", timezoneId: "UTC" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
