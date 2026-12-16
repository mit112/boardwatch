import type { Page, Request } from "@playwright/test";

import { expect, test } from "./viewer";

/*
 * Several jobs at once and saved views on the wide Jobs screen, against the real server: what one
 * click or key sends, what comes back, and where the cursor is afterwards.
 */

const SIZE = { width: 2560, height: 1300 } as const;
const jobs = (page: Page) => page.getByRole("listbox");
const options = (page: Page) => jobs(page).getByRole("option");
const bar = (page: Page) => page.getByRole("group", { name: "Picked jobs" });
const rail = (page: Page) => page.getByRole("navigation", { name: "Job lists" });
const focusIsLost = (page: Page) => page.evaluate(() => document.activeElement === document.body);
const bodyOf = (request: Request): { job_ids: number[] } => request.postDataJSON() as { job_ids: number[] };

async function open(page: Page, viewer: { url: string }) {
  await page.setViewportSize(SIZE);
  await page.goto(viewer.url);
  await expect(options(page).first()).toBeVisible({ timeout: 15_000 });
}

const posts = (page: Page): Request[] => {
  const seen: Request[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST") seen.push(request);
  });
  return seen;
};

test("a range pick writes once with those jobs, keeps the cursor in the list, and Undo restores what the server wrote", async ({ page, viewer }) => {
  await open(page, viewer);
  const before = await options(page).count();
  const seen = posts(page);

  await options(page).nth(2).click({ modifiers: ["Shift"] });
  await expect(bar(page).getByText("3 picked")).toBeVisible();
  // At rest there were no checkboxes; now every row has a mark, and the list says it is multiple choice.
  await expect(jobs(page)).toHaveAttribute("aria-multiselectable", "true");
  await expect(jobs(page).locator('[aria-selected="true"]')).toHaveCount(3);
  expect(seen).toHaveLength(0); // picking writes nothing

  const skip = page.waitForResponse((response) => response.url().endsWith("/api/queue/skip"));
  await bar(page).getByRole("button", { name: "Skip" }).click();
  const answer = await skip;
  const sent = bodyOf(answer.request()).job_ids;
  const wrote = ((await answer.json()) as { skipped: number[] }).skipped;
  expect(sent).toHaveLength(3);
  expect(wrote.slice().sort((a, b) => a - b)).toEqual(sent.slice().sort((a, b) => a - b));
  expect(seen.filter((request) => request.url().endsWith("/api/queue/skip"))).toHaveLength(1);
  await expect(options(page)).toHaveCount(before - 3);
  await expect(bar(page)).toHaveCount(0);
  expect(await focusIsLost(page)).toBe(false);

  const undo = page.waitForRequest((request) => request.url().endsWith("/api/queue/unskip"));
  await page.getByRole("button", { name: /Undo/ }).click();
  expect(bodyOf(await undo).job_ids.slice().sort((a, b) => a - b)).toEqual(wrote.slice().sort((a, b) => a - b));
  await expect(options(page)).toHaveCount(before);
});

test("Cmd+A picks nothing, and a held s writes once", async ({ page, viewer }) => {
  await open(page, viewer);
  const seen = posts(page);
  await options(page).first().focus();
  await page.keyboard.press("Meta+a");
  await page.keyboard.press("Control+a");
  await expect(bar(page)).toHaveCount(0);

  await page.keyboard.press("x");
  await page.keyboard.press("Shift+ArrowDown");
  await expect(bar(page).getByText("2 picked")).toBeVisible();
  await page.keyboard.down("s");
  await page.keyboard.down("s");
  await page.keyboard.down("s");
  await page.keyboard.up("s");
  await expect(bar(page)).toHaveCount(0);
  expect(seen.filter((request) => request.url().endsWith("/api/queue/skip"))).toHaveLength(1);
  expect(seen).toHaveLength(1);
  expect(await focusIsLost(page)).toBe(false);
});

test("Escape cancels, and a different list clears what was picked", async ({ page, viewer }) => {
  await open(page, viewer);
  await options(page).first().focus();
  await page.keyboard.press("x");
  await expect(bar(page)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(bar(page)).toHaveCount(0);

  await options(page).nth(1).click({ modifiers: ["Shift"] });
  await expect(bar(page)).toBeVisible();
  await rail(page).getByRole("button", { name: /Set aside/ }).click();
  await expect(bar(page)).toHaveCount(0);
  await expect(jobs(page)).not.toHaveAttribute("aria-multiselectable", "true");
});

test("a view is saved in the Filter popup, kept across a reload, applied, and deleted with one Undo", async ({ page, viewer }) => {
  await open(page, viewer);
  await page.getByRole("button", { name: /^Filter/ }).click();
  await expect(page.getByText("Save this view")).toHaveCount(0); // nothing is set yet
  await page.keyboard.press("Escape");

  const all = await options(page).count();
  await page.getByRole("searchbox", { name: "Search jobs" }).fill("engineer");
  await page.getByRole("button", { name: /^Filter/ }).click();
  await page.getByLabel("Save this view").fill("Engineers");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  const mine = rail(page).getByRole("button", { name: "Engineers", exact: true });
  await expect(mine).toHaveAttribute("aria-current", "true");
  const matching = await options(page).count();

  await page.reload();
  await expect(options(page).first()).toBeVisible({ timeout: 15_000 });
  await expect(rail(page).getByText("Your views")).toBeVisible();
  await page.getByRole("searchbox", { name: "Search jobs" }).fill("");
  await expect(options(page)).toHaveCount(all);
  await expect(mine).not.toHaveAttribute("aria-current", "true");
  await mine.click();
  await expect(options(page)).toHaveCount(matching);
  await expect(page.getByRole("searchbox", { name: "Search jobs" })).toHaveValue("engineer");

  await mine.focus();
  await page.keyboard.press("Delete");
  await expect(rail(page).getByRole("button", { name: "Engineers", exact: true })).toHaveCount(0);
  expect(await focusIsLost(page)).toBe(false);
  await page.getByRole("button", { name: /Undo/ }).click();
  await expect(rail(page).getByRole("button", { name: "Engineers", exact: true })).toBeVisible();
});

test("a view saved on the narrow page applies here, and broken storage leaves the page whole", async ({ page, viewer }) => {
  await page.addInitScript(() => {
    window.localStorage.setItem(
      "boardwatch.queue.views",
      JSON.stringify([
        {
          name: "From the narrow page",
          view: { query: "engineer", minScore: "99", applyFirst: "1", facet: "review", lens: "all", sort: '{"key":"age","direction":"asc"}' },
        },
      ]),
    );
  });
  await open(page, viewer);
  await rail(page).getByRole("button", { name: "From the narrow page", exact: true }).click();
  await expect(page.getByRole("searchbox", { name: "Search jobs" })).toHaveValue("engineer");
  await expect(options(page).first()).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Order" })).toHaveValue("age:asc");

  const broken = await page.context().newPage();
  await broken.addInitScript(() => {
    window.localStorage.setItem("boardwatch.queue.views", "{broken");
  });
  await open(broken, viewer);
  await expect(rail(broken).getByText("Your views")).toHaveCount(0);
});
