import type { Page } from "@playwright/test";

import { expect, test } from "./viewer";

/*
 * Recording, undoing and skipping against the real server and store. The seeded queue's apply
 * lane, in rank order, is ML Engineer, Platform Engineer, the long SRE title, Backend Engineer,
 * Data Engineer; the summary starts at 1 today and 2 in the past 7 days.
 */

const SRE_TITLE =
  "Senior Staff Principal Distinguished Site Reliability and Platform Infrastructure Engineer, " +
  "Cloud Data Services and Developer Experience (Remote-Eligible)";

type Viewer = { origin: string; token: string };

async function apiJson(page: Page, viewer: Viewer, path: string): Promise<unknown> {
  const response = await page.request.get(viewer.origin + path, {
    headers: { Authorization: "Bearer " + viewer.token },
  });
  expect(response.status()).toBe(200);
  return response.json();
}

interface AppliedRowShape {
  posting_id: number | null;
  status: string;
  company: string | null;
  title: string | null;
}

async function appliedRows(page: Page, viewer: Viewer): Promise<AppliedRowShape[]> {
  const body = (await apiJson(page, viewer, "/api/applied")) as { rows: AppliedRowShape[] };
  return body.rows;
}

async function queueTitles(page: Page, viewer: Viewer): Promise<string[]> {
  const body = (await apiJson(page, viewer, "/api/queue")) as { rows: { title: string }[] };
  return body.rows.map((row) => row.title);
}

function applyGrid(page: Page) {
  return page.getByRole("grid", { name: "No check held these back" });
}

async function openJob(page: Page, title: string): Promise<void> {
  await applyGrid(page).getByRole("row").filter({ hasText: title }).getByRole("button").first().click();
  await expect(page.getByRole("button", { name: "Record application" })).toBeVisible({ timeout: 10_000 });
}

async function expectCounts(page: Page, today: number, week: number): Promise<void> {
  const summary = page.getByRole("region", { name: "Summary" });
  await expect(summary.getByText(`${today} today`)).toBeVisible();
  await expect(summary.getByText(`${week} in the past 7 days`)).toBeVisible();
}

test("recording from the workspace holds the pending heading, then confirms, and survives a reload", async ({
  page,
  viewer,
}) => {
  // Let the server write, but hold its answer back, so the pending panel can be seen waiting.
  let releaseWrite: () => void = () => undefined;
  await page.route("**/api/queue/1/applied", async (route) => {
    const held = new Promise<void>((resolve) => {
      releaseWrite = resolve;
    });
    const upstream = await route.fetch();
    await held;
    await route.fulfill({ response: upstream });
  });

  await page.goto(viewer.url);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expectCounts(page, 1, 2);

  await openJob(page, "Backend Engineer");
  await page.getByRole("button", { name: "Record application" }).click();

  await expect(page.getByRole("heading", { name: "Recording your application for Acme a1…" })).toBeVisible();
  await expect(page.getByRole("heading", { name: /Application recorded/ })).toHaveCount(0);
  await expectCounts(page, 1, 2);

  releaseWrite();
  await expect(page.getByRole("heading", { name: "Application recorded for Acme a1." })).toBeVisible();
  await expectCounts(page, 2, 3);

  const applied = await appliedRows(page, viewer);
  const mine = applied.filter((row) => row.posting_id === 1);
  expect(mine).toHaveLength(1);
  expect(mine[0]?.status).toBe("applied");

  await page.reload();
  // A row that stayed, first: a list that has not loaded yet has no rows at all.
  await expect(applyGrid(page).getByText("Data Engineer", { exact: true })).toBeVisible();
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Applied" }).click();
  await expect(
    page.getByRole("region", { name: "Application history" }).getByText("Backend Engineer", { exact: true }),
  ).toBeVisible();
});

test("keyboard undo lands focus on the workspace and withdraws the application", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();

  await openJob(page, "Backend Engineer");
  await page.getByRole("button", { name: "Record application" }).click();
  await expect(page.getByRole("heading", { name: "Application recorded for Acme a1." })).toBeVisible();
  await expectCounts(page, 2, 3);

  await page.getByRole("button", { name: "Undo" }).first().focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Backend Engineer" })).toBeVisible();
  await expect(page.locator("#lead-detail")).toBeFocused();
  await expectCounts(page, 1, 2);

  const withdrawn = (await appliedRows(page, viewer)).filter((row) => row.posting_id === 1);
  expect(withdrawn).toHaveLength(1);
  expect(withdrawn[0]?.status).toBe("withdrawn");

  await page.reload();
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();
});

test("a refused write restores the row, shows the error and writes nothing", async ({ page, viewer }) => {
  // Refuse only once the row has left the list; an instant refusal would find it still there.
  let refuse: () => void = () => undefined;
  const rowLeft = new Promise<void>((resolve) => {
    refuse = resolve;
  });
  await page.route("**/api/queue/1/applied", async (route) => {
    await rowLeft;
    await route.abort();
  });

  await page.goto(viewer.url);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expectCounts(page, 1, 2);

  await openJob(page, "Backend Engineer");
  await page.getByRole("button", { name: "Record application" }).click();
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toHaveCount(0);
  refuse();

  await expect(
    page.getByText("Could not record the application for Acme a1 — nothing was saved, and the job is back on your list. Try again in a moment."),
  ).toBeVisible();
  await expect(page.getByRole("heading", { name: /Application recorded/ })).toHaveCount(0);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expectCounts(page, 1, 2);

  const applied = await appliedRows(page, viewer);
  expect(applied.filter((row) => row.posting_id === 1)).toHaveLength(0);
});

test("two Record clicks in the same instant write one application", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();

  await openJob(page, "Backend Engineer");
  const writes: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST") writes.push(new URL(request.url()).pathname);
  });
  const record = page.getByRole("button", { name: "Record application" });
  // A real second click waits for the first to finish; dispatching both clicks synchronously is
  // the double click a reader actually makes, and the lock has to refuse the second.
  await record.evaluate((element: HTMLElement) => {
    element.click();
    element.click();
  });

  await expect(page.getByRole("heading", { name: "Application recorded for Acme a1." })).toBeVisible();
  await expectCounts(page, 2, 3);

  const mine = (await appliedRows(page, viewer)).filter((row) => row.posting_id === 1);
  expect(mine).toHaveLength(1);
  expect(mine[0]?.status).toBe("applied");
  // The server keeps one application however many writes arrive, so the page's own lock shows here.
  expect(writes).toEqual(["/api/queue/1/applied"]);
});

test("skipping one job and undoing puts it back in the queue and the API", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  const grid = applyGrid(page);
  await expect(grid.getByText("ML Engineer", { exact: true })).toBeVisible();

  const mlRow = grid.getByRole("row").filter({ hasText: "ML Engineer" });
  await mlRow.click();
  await page.keyboard.press("s");
  await expect(mlRow).toHaveCount(0);
  await expect(page.getByText("Skipped Acme a5 — ML Engineer")).toBeVisible();
  await expect.poll(() => queueTitles(page, viewer)).toEqual(["Platform Engineer", SRE_TITLE, "Backend Engineer", "Data Engineer"]);

  await page.getByRole("button", { name: "Undo" }).first().click();
  await expect(grid.getByText("ML Engineer", { exact: true })).toBeVisible();
  await expect.poll(() => queueTitles(page, viewer)).toEqual([
    "ML Engineer",
    "Platform Engineer",
    SRE_TITLE,
    "Backend Engineer",
    "Data Engineer",
  ]);
});

test("skipping a batch and undoing restores the batch in the queue and the API", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  const grid = applyGrid(page);
  await expect(grid.getByText("Platform Engineer", { exact: true })).toBeVisible();

  await page.getByRole("checkbox", { name: "Select: Platform Engineer at Acme a4" }).check();
  await page.getByRole("checkbox", { name: "Select: Backend Engineer at Acme a1" }).check();
  await expect(page.getByRole("group", { name: "Bulk actions" })).toBeVisible();
  await page.getByRole("button", { name: "Skip 2 selected jobs" }).click();

  await expect(page.getByText("Skipped 2")).toBeVisible();
  await expect(grid.getByText("Platform Engineer", { exact: true })).toHaveCount(0);
  await expect(grid.getByText("Backend Engineer", { exact: true })).toHaveCount(0);
  await expect.poll(() => queueTitles(page, viewer)).toEqual(["ML Engineer", SRE_TITLE, "Data Engineer"]);

  await page.getByRole("button", { name: "Undo" }).first().click();
  await expect(grid.getByText("Platform Engineer", { exact: true })).toBeVisible();
  await expect(grid.getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expect.poll(() => queueTitles(page, viewer)).toEqual([
    "ML Engineer",
    "Platform Engineer",
    SRE_TITLE,
    "Backend Engineer",
    "Data Engineer",
  ]);
});

test("the next job opened after recording is the next one in the visible order", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(applyGrid(page).getByText("Backend Engineer", { exact: true })).toBeVisible();

  // Company A–Z puts Backend Engineer (Acme a1) first and the long SRE title (Acme a2) second —
  // the rank order would have opened ML Engineer first and Platform Engineer next.
  await page.getByLabel("Sort by").selectOption("company:asc");
  await openJob(page, "Backend Engineer");
  await expect(page.locator("#lead-detail-title")).toHaveText("Backend Engineer");

  await page.getByRole("button", { name: "Record application" }).click();
  await expect(page.getByRole("heading", { name: "Application recorded for Acme a1." })).toBeVisible();
  await page.getByRole("button", { name: "Continue to next role" }).click();

  await expect(page.locator("#lead-detail-title")).toHaveText(SRE_TITLE);
  expect((await appliedRows(page, viewer)).filter((row) => row.posting_id === 1)).toHaveLength(1);
});
