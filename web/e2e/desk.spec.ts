import type { Page } from "@playwright/test";

import { expect, test } from "./viewer";

/*
 * The wide Jobs screen against the real server: the lists, the list, the job, the checks and the
 * kit side by side. The other specs run at 1280 px, where the one-column page is drawn instead.
 */

const SIZES = [
  { width: 2560, height: 1300 },
  { width: 1440, height: 900 },
] as const;

const jobs = (page: Page) => page.getByRole("listbox");
const title = (page: Page) => page.getByRole("heading", { level: 1 });
const focusIsLost = (page: Page) => page.evaluate(() => document.activeElement === document.body);

async function open(page: Page, viewer: { url: string }, size: { width: number; height: number }) {
  await page.setViewportSize(size);
  await page.goto(viewer.url);
  await expect(jobs(page).getByRole("option").first()).toBeVisible({ timeout: 15_000 });
}

for (const scheme of ["dark", "light"] as const) {
  for (const size of SIZES) {
    test(`fits ${String(size.width)} px in ${scheme}, with every panel whole`, async ({ page, viewer }) => {
      await page.emulateMedia({ colorScheme: scheme });
      await open(page, viewer, size);
      const measured = await page.evaluate(() => ({
        sideways: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        down: document.documentElement.scrollHeight - document.documentElement.clientHeight,
        headings: document.querySelectorAll("h1").length,
        nodes: document.querySelectorAll("*").length,
      }));
      expect(measured.sideways).toBe(0);
      expect(measured.down).toBe(0);
      expect(measured.headings).toBe(1);
      expect(measured.nodes).toBeLessThan(2000);
      for (const name of ["Job", "Check before you apply", "Apply kit"]) {
        const role = name === "Job" ? "article" : "region";
        const box = await page.getByRole(role, { name, exact: true }).boundingBox();
        expect(box, name).not.toBeNull();
        expect((box?.x ?? 0) + (box?.width ?? 0), name).toBeLessThanOrEqual(size.width);
        expect((box?.y ?? 0) + (box?.height ?? 0), name).toBeLessThanOrEqual(size.height);
      }
      const actions = await page.getByRole("group", { name: "Actions" }).boundingBox();
      expect((actions?.y ?? 0) + (actions?.height ?? 0)).toBeLessThanOrEqual(size.height);
      // Rows are 64 px, which is what puts at least 15 jobs on the owner's window.
      const row = await jobs(page).getByRole("option").first().boundingBox();
      expect(row?.height).toBe(64);
    });
  }
}

test("the keys walk the list, act on the row, and never lose the cursor", async ({ page, viewer }) => {
  await open(page, viewer, SIZES[0]);
  const options = jobs(page).getByRole("option");
  const before = await options.count();
  const first = (await title(page).textContent()) ?? "";
  await options.first().focus();
  await page.keyboard.press("j");
  await expect(title(page)).not.toHaveText(first);
  const second = (await title(page).textContent()) ?? "";
  await page.keyboard.press("k");
  await expect(title(page)).toHaveText(first);
  expect(await focusIsLost(page)).toBe(false);

  await page.keyboard.press("Enter");
  expect(await page.evaluate(() => document.activeElement?.contains(document.querySelector("article")))).toBe(true);
  await page.keyboard.press("Escape");
  await expect(options.first()).toBeFocused();

  const written = page.waitForResponse((response) => /\/api\/queue\/\d+\/applied$/.test(response.url()));
  await page.keyboard.press("a");
  expect((await written).status()).toBe(200);
  await expect(options).toHaveCount(before - 1);
  await expect(title(page)).toHaveText(second);
  expect(await focusIsLost(page)).toBe(false);

  await page.getByRole("button", { name: /Undo/ }).click();
  await expect(options).toHaveCount(before);
  expect(await focusIsLost(page)).toBe(false);
});

test("Open form opens one tab, records nothing, and only then asks", async ({ page, viewer, context }) => {
  await open(page, viewer, SIZES[0]);
  let writes = 0;
  page.on("request", (request) => {
    if (request.method() === "POST") writes += 1;
  });
  // The first seeded job with a usable link.
  while ((await page.getByRole("link", { name: /Open form/ }).count()) === 0) {
    await jobs(page).getByRole("option", { selected: true }).focus();
    await page.keyboard.press("j");
  }
  await expect(page.getByText("Did you send it?")).toHaveCount(0);
  const tab = context.waitForEvent("page");
  await page.getByRole("link", { name: /Open form/ }).click();
  await tab;
  await page.bringToFront();
  await expect(page.getByText("Did you send it?")).toBeVisible();
  expect(context.pages()).toHaveLength(2);
  expect(writes).toBe(0);
});

test("a mark is shown from its check, inside the job panel", async ({ page, viewer }) => {
  await open(page, viewer, SIZES[1]);
  const show = page.getByRole("button", { name: "Show in text" });
  for (let step = 0; step < 8 && (await show.count()) === 0; step += 1) {
    await jobs(page).getByRole("option", { selected: true }).focus();
    await page.keyboard.press("j");
    await page.waitForTimeout(400);
  }
  if ((await show.count()) === 0) test.skip(true, "no seeded job carries an open check with a quote");
  await show.first().click();
  await expect(page.locator("mark").first()).toBeInViewport();
});

test("the lists are separate, and Set aside holds what a check held", async ({ page, viewer }) => {
  await open(page, viewer, SIZES[0]);
  const rail = page.getByRole("navigation", { name: "Job lists" });
  const count = async (name: RegExp) =>
    Number(((await rail.getByRole("button", { name }).textContent()) ?? "").replace(/\D/g, ""));
  expect(await jobs(page).getByRole("option").count()).toBe(await count(/Next up/));
  await rail.getByRole("button", { name: /Set aside/ }).click();
  await expect(jobs(page).getByRole("option")).toHaveCount(await count(/Set aside/));
  expect(await focusIsLost(page)).toBe(false);
});
