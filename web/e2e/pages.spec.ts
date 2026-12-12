/*
 * The applied, filtered-out and runs pages against the real server, and what the queue says when
 * the API fails. Every write is checked again through the API and after a reload.
 */
import type { Locator, Page } from "@playwright/test";

import { expect, test } from "./viewer";
import type { Viewer } from "./server.mjs";

interface AppliedApiRow {
  application_id: number;
  job_id: number;
  company: string;
  status: string;
  follow_up: string | null;
  submitted_at: string;
}

interface AppliedApi {
  rows: AppliedApiRow[];
}

interface EventsApi {
  events: { note: string | null }[];
}

/** A second read of the store, through the API with the viewer's own token. */
async function getJson<T>(page: Page, viewer: Viewer, path: string): Promise<T> {
  const response = await page.request.get(viewer.origin + path, {
    headers: { Authorization: `Bearer ${viewer.token}` },
  });
  expect(response.status()).toBe(200);
  return (await response.json()) as T;
}

function appliedRow(page: Page, company: string): Locator {
  return page.getByRole("row").filter({ hasText: company });
}

/** The day a stored instant reads as, with its year — an independent formatting of the API's stamp. */
function dayLabel(iso: string): string {
  return new Date(iso).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

test("the two seeded applications show with their dates", async ({ page, viewer }) => {
  const applied = await getJson<AppliedApi>(page, viewer, "/api/applied");
  expect(applied.rows).toHaveLength(2);
  const byCompany = new Map(applied.rows.map((row) => [row.company, row]));

  await page.goto(viewer.url);
  // The queue first: what happens to a click during the first load is not this test's subject.
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Applied" }).click();

  const today = byCompany.get("Acme h1");
  const earlier = byCompany.get("Acme h2");
  if (today === undefined || earlier === undefined) throw new Error("seeded rows missing from API");

  const todayRow = appliedRow(page, "Acme h1");
  await expect(todayRow.getByText("Data Engineer", { exact: true })).toBeVisible();
  await expect(todayRow).toContainText(dayLabel(today.submitted_at));

  const earlierRow = appliedRow(page, "Acme h2");
  await expect(earlierRow.getByText("Data Engineer", { exact: true })).toBeVisible();
  await expect(earlierRow).toContainText(dayLabel(earlier.submitted_at));

  // One recorded today, one three days ago — the dates differ by exactly that much.
  const threeDaysAgo = new Date(Date.now() - 3 * 86_400_000).toISOString();
  expect(dayLabel(today.submitted_at)).toBe(dayLabel(new Date().toISOString()));
  expect(dayLabel(earlier.submitted_at)).toBe(dayLabel(threeDaysAgo));
});

test("a status move, a note and a follow-up survive a reload and match the API", async ({
  page,
  viewer,
}) => {
  const before = await getJson<AppliedApi>(page, viewer, "/api/applied");
  const target = before.rows.find((row) => row.company === "Acme h1");
  if (target === undefined) throw new Error("Acme h1 missing from API");
  const named = "Acme h1 — Data Engineer";

  await page.goto(viewer.url);
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Applied" }).click();
  const row = appliedRow(page, "Acme h1");
  await expect(row.getByText("Data Engineer", { exact: true })).toBeVisible();

  // Move the status; the API and a reload both have to agree.
  const statusSaved = page.waitForResponse(
    (r) =>
      r.url() === `${viewer.origin}/api/applications/${String(target.application_id)}/status` &&
      r.request().method() === "POST",
  );
  await row
    .getByRole("combobox", { name: `Status of ${named}` })
    .selectOption("interviewing");
  expect((await statusSaved).status()).toBe(200);

  let applied = await getJson<AppliedApi>(page, viewer, "/api/applied");
  expect(applied.rows.find((r) => r.application_id === target.application_id)?.status).toBe(
    "interviewing",
  );
  await page.reload();
  await expect(
    appliedRow(page, "Acme h1").getByRole("combobox", { name: `Status of ${named}` }),
  ).toHaveValue("interviewing");

  // Add a note in the history; it is in the ledger over the API and after a reload.
  const note = "Recruiter screen booked for Tuesday";
  await appliedRow(page, "Acme h1")
    .getByRole("button", { name: `History of ${named}` })
    .click();
  const noteBox = page.getByRole("textbox", { name: `Add a note to ${named}` });
  await noteBox.fill(note);
  const noteSaved = page.waitForResponse(
    (r) =>
      r.url() === `${viewer.origin}/api/applications/${String(target.application_id)}/note` &&
      r.request().method() === "POST",
  );
  await page.getByRole("button", { name: "Save note" }).click();
  expect((await noteSaved).status()).toBe(200);
  await expect(page.getByText(note, { exact: true })).toBeVisible();

  const events = await getJson<EventsApi>(
    page,
    viewer,
    `/api/applications/${String(target.application_id)}/events`,
  );
  expect(events.events.map((event) => event.note)).toContain(note);

  await page.reload();
  await appliedRow(page, "Acme h1")
    .getByRole("button", { name: `History of ${named}` })
    .click();
  await expect(page.getByText(note, { exact: true })).toBeVisible();

  // Pin a follow-up thirty days out, then clear it; each survives a reload and matches the API.
  const inThirtyDays = new Date();
  inThirtyDays.setUTCDate(inThirtyDays.getUTCDate() + 30);
  const followUpDay = inThirtyDays.toISOString().slice(0, 10);

  const followUpInput = appliedRow(page, "Acme h1").getByLabel(`Follow up on ${named}`);
  const followUpSaved = page.waitForResponse(
    (r) =>
      r.url() === `${viewer.origin}/api/applied/${String(target.job_id)}/followup` &&
      r.request().method() === "POST",
  );
  await followUpInput.fill(followUpDay);
  await followUpInput.press("Enter");
  expect((await followUpSaved).status()).toBe(200);

  applied = await getJson<AppliedApi>(page, viewer, "/api/applied");
  expect(applied.rows.find((r) => r.application_id === target.application_id)?.follow_up).toBe(
    followUpDay,
  );
  await page.reload();
  await expect(appliedRow(page, "Acme h1").getByText(`follow-up ${followUpDay}`, { exact: true })).toBeVisible();
  await expect(appliedRow(page, "Acme h1").getByLabel(`Follow up on ${named}`)).toHaveValue(
    followUpDay,
  );

  const followUpCleared = page.waitForResponse(
    (r) =>
      r.url() === `${viewer.origin}/api/applied/${String(target.job_id)}/unfollowup` &&
      r.request().method() === "POST",
  );
  await appliedRow(page, "Acme h1")
    .getByRole("button", { name: `Clear follow-up for ${named}` })
    .click();
  expect((await followUpCleared).status()).toBe(200);

  applied = await getJson<AppliedApi>(page, viewer, "/api/applied");
  expect(applied.rows.find((r) => r.application_id === target.application_id)?.follow_up).toBeNull();

  await page.reload();
  await expect(appliedRow(page, "Acme h1").getByLabel(`Follow up on ${named}`)).toHaveValue("");
  await expect(
    appliedRow(page, "Acme h1").getByText(`follow-up ${followUpDay}`, { exact: true }),
  ).toHaveCount(0);
});

test("the newest run has no funnel, so the page falls back and says the thin one cannot be drawn", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await page.getByRole("button", { name: "Runs" }).click();

  await expect(page.getByRole("heading", { name: "Runs", exact: true })).toBeVisible();
  // Run 2 is newest and has no funnel artifact; run 1's file is thin on purpose.
  const alert = page.getByRole("alert");
  await expect(
    alert.getByRole("heading", { name: "The funnel for run 1 can't be drawn." }),
  ).toBeVisible();
  await expect(alert).toContainText("missing parts this page needs");

  // Not blank: the picker and the run's own summary are still there.
  await expect(page.getByRole("combobox", { name: "Run" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Run summary" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Run funnel" })).toHaveCount(0);
});

// Hand-written, shaped like a stored funnel artifact. Run 1's own file is thin, so the route
// answers for it instead; run 2 still 404s, which exercises the fallback on the way in.
const FULL_FUNNEL = {
  artifact_version: 6,
  run_id: 1,
  started_at: "2026-08-26T11:40:00+00:00",
  finished_at: "2026-08-26T12:00:00+00:00",
  reconciles: true,
  fatal: null,
  errors: [],
  gate: {
    instrumented: true,
    judged: 812,
    eligible: 466,
    ineligible: 291,
    uncertain: 55,
    failed_open_batches: 2,
  },
  stage_durations: [
    { name: "scan", seconds: 604.118 },
    { name: "eligibility", seconds: 12.345 },
  ],
  lanes: [
    {
      name: "hiringcafe",
      counts: {
        body_inline: 1902,
        body_fetched: 0,
        fetch_refused: 0,
        fetch_gone: 0,
        fetch_unavailable: 0,
        dependency_missing: 0,
        extracted_empty: 12,
        rejected_login_wall: 0,
        rejected_quality_gate: 41,
        not_attemptable: 255,
      },
      attempted: 2210,
      resolved: 1902,
      is_silent_outage: false,
      admitted: ["greenhouse:vercel"],
      refused: [],
      search_pages: [],
      fetch_seconds: 18.203,
      apply_seconds: 6.918,
      stage_elapsed_seconds: 391.06,
    },
  ],
  scan: {
    ran: true,
    boards_attempted: 124,
    boards_complete: 121,
    boards_partial: 0,
    boards_unchanged: 0,
    boards_failed: 3,
    postings_seen: 19844,
  },
  coverage: {
    leads_measured: 8,
    leads_with_fraction: 5,
    mean_fraction: 0.61,
    median_fraction: 0.64,
    top_missing: [{ term: "kubernetes", count: 5 }],
  },
  stages: [
    {
      name: "scan",
      entered: 19844,
      advanced: 19617,
      drops: [{ reason: "board_failed", count: 189, note: "3 boards returned 5xx or timed out" }],
      reconciled: true,
      instrumented: true,
      derived: false,
      note: "",
      run_scoped_attribution: null,
    },
    {
      name: "eligibility",
      entered: 19461,
      advanced: 3771,
      drops: [{ reason: "ineligible", count: 1204, note: "" }],
      reconciled: true,
      instrumented: true,
      derived: false,
      note: "",
      run_scoped_attribution: null,
    },
    {
      name: "delivery",
      entered: null,
      advanced: null,
      drops: [],
      reconciled: null,
      instrumented: false,
      derived: false,
      note: "queue projection did not report",
      run_scoped_attribution: null,
    },
  ],
  sources: [
    {
      provider: "greenhouse",
      board_slug: "stripe",
      company_source: "seed",
      open_postings: 412,
      unique: 402,
      assisted: 10,
      eligible: 96,
      leads: 2,
      applied: 0,
    },
  ],
};

test("a full funnel draws every stage, and an unmeasured stage never reads as zero", async ({
  page,
  viewer,
}) => {
  // A glob, not the absolute URL: a bare `/api/runs/1` string also matches the `/api/runs` list
  // request, which then never reaches the server. Everything else goes to the real server.
  await page.route("**/api/runs/1", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(FULL_FUNNEL),
    });
  });

  await page.goto(viewer.url);
  await page.getByRole("button", { name: "Runs" }).click();

  await expect(
    page.getByText(
      "Showing run 1 — the newest run with a stored funnel. Run 2 is listed but has none.",
    ),
  ).toBeVisible();
  await expect(page.getByRole("heading", { name: "Run funnel" })).toBeVisible();

  await expect(page.getByRole("heading", { name: "scan", exact: true })).toBeVisible();
  await expect(page.getByText("19,844 entered → 19,617 advanced")).toBeVisible();
  await expect(page.getByText("604.1 s")).toBeVisible();
  await expect(page.getByText("board_failed")).toBeVisible();

  await expect(page.getByRole("heading", { name: "eligibility", exact: true })).toBeVisible();
  await expect(page.getByText("19,461 entered → 3,771 advanced")).toBeVisible();
  await expect(page.getByText("1,204")).toBeVisible();

  const gate = page.getByRole("region", { name: "Final eligibility gate" });
  await expect(gate).toContainText("812");
  await expect(gate).toContainText("466");
  await expect(gate).toContainText("291");
  await expect(gate).toContainText("55");
  await expect(gate).toContainText("2 batches failed open");

  const delivery = page
    .getByRole("listitem")
    .filter({ hasText: "queue projection did not report" });
  await expect(page.getByRole("heading", { name: "delivery", exact: true })).toBeVisible();
  await expect(delivery).toContainText("not instrumented");
  await expect(delivery).toContainText("not the same as measuring zero");
  await expect(delivery).not.toContainText("0 entered");
});

test("a 500 on the queue shows the documented message, and retrying loads the real queue", async ({
  page,
  viewer,
}) => {
  const queue = "**/api/queue";
  await page.route(queue, async (route) => {
    await route.fulfill({ status: 500, contentType: "application/json", body: "{}" });
  });

  await page.goto(viewer.url);
  const alert = page.getByRole("alert");
  await expect(alert.getByRole("heading", { name: "The jobs could not be loaded." })).toBeVisible();
  await expect(alert.getByText("500 from /api/queue")).toBeVisible();
  await expect(page.getByText("Backend Engineer", { exact: true })).toHaveCount(0);

  await page.unroute(queue);
  await alert.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
});

test("a dropped connection on the queue shows the documented message, and retrying loads the real queue", async ({
  page,
  viewer,
}) => {
  const queue = "**/api/queue";
  await page.route(queue, async (route) => {
    await route.abort("failed");
  });

  await page.goto(viewer.url);
  const alert = page.getByRole("alert");
  await expect(alert.getByRole("heading", { name: "The jobs could not be loaded." })).toBeVisible();
  await expect(alert.getByText("Failed to fetch")).toBeVisible();

  await page.unroute(queue);
  await alert.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
});

test("a queue answer that is not JSON shows the documented message, and retrying loads the real queue", async ({
  page,
  viewer,
}) => {
  const queue = "**/api/queue";
  await page.route(queue, async (route) => {
    await route.fulfill({ status: 200, contentType: "text/plain", body: "not json" });
  });

  await page.goto(viewer.url);
  const alert = page.getByRole("alert");
  await expect(alert.getByRole("heading", { name: "The jobs could not be loaded." })).toBeVisible();
  await expect(alert.getByRole("button", { name: "Try again" })).toBeVisible();
  await expect(page.getByText("Backend Engineer", { exact: true })).toHaveCount(0);

  await page.unroute(queue);
  await alert.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
});

test("a 401 mid-session shows the documented message and forgets the token", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => window.localStorage.getItem("boardwatch.web-token")))
    .not.toBeNull();

  await page.route("**/api/applied", async (route) => {
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({ error: "unauthorized" }),
    });
  });
  await page.getByRole("button", { name: "Applied" }).click();

  await expect(
    page.getByRole("heading", { name: "Your applied history could not be loaded." }),
  ).toBeVisible();
  await expect(
    page.getByText("Not authorised. Re-open the URL the CLI printed — it carries the token."),
  ).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => window.localStorage.getItem("boardwatch.web-token")))
    .toBeNull();
});

test("every page reached through the navigation logs no console error and throws nothing", async ({
  page,
  viewer,
}) => {
  const errors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(`${message.location().url} ${message.text()}`);
  });
  page.on("pageerror", (error) => {
    errors.push(String(error));
  });

  await page.goto(viewer.url);
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Needs you" }).click();
  await expect(page.getByRole("heading", { name: "Needs you" })).toBeVisible();
  await expect(page.getByText("Loading items to review…")).toBeHidden();

  await page.getByRole("button", { name: "Applied" }).click();
  await expect(page.getByText("Acme h1", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Filtered out" }).click();
  await expect(
    page.getByText("No delivered job has been filtered out right now."),
  ).toBeVisible();

  await page.getByRole("button", { name: "Runs" }).click();
  await expect(
    page
      .getByRole("alert")
      .getByRole("heading", { name: "The funnel for run 1 can't be drawn." }),
  ).toBeVisible();

  await page.getByRole("button", { name: "Jobs" }).click();
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();

  // The one documented 404: the newest run has no funnel artifact stored.
  const noFunnel = `${viewer.origin}/api/runs/2 `;
  expect(errors.filter((text) => !text.startsWith(noFunnel))).toEqual([]);
  expect(errors.filter((text) => text.startsWith(noFunnel))).not.toEqual([]);
});
