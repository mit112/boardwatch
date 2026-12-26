import { LONG_TITLE, alter, left, openJobs, title, wholeSession } from "./jobs";
import { expect, test } from "./viewer";

/* The tiers in a real browser. The seed's profile targets no level, so its jobs have none: these are put
   on the server's answer on its way. What decides a tier is `tests/unit/test_job_tiers.py`. */
const TIER: Record<string, object> = {
  "Platform Engineer": { job_tier: { tier: "silver", reason: "top_no_level" } },
  "Backend Engineer": { job_tier: { tier: "gold", reason: "new_grad_top" } },
  "Data Engineer": { job_tier: { tier: "staffing", reason: "staffing" } },
};

test("Gold in the header opens the gold jobs, says why, and the way back is there after a reload", async ({ page, viewer }) => {
  await alter(page, (name) => TIER[name] ?? null);
  await page.goto(viewer.url);
  await expect(title(page)).toHaveText("Backend Engineer"); // fourth in the server's order
  await expect(page.locator(".hero .tier")).toHaveText("Gold New-grad job at a top employer, and new");
  await page.getByRole("link", { name: "Gold 1" }).click();
  await expect(left(page)).toHaveText("1 left");
  await page.reload();
  await expect(left(page)).toHaveText("1 left");
  await page.getByRole("button", { name: "Back to your session" }).click();
  await expect(left(page)).toHaveText("5 left");
});

test("a job that asks for a year stands right after gold, and one whose own ad is rejected says so", async ({ page, viewer }) => {
  const now: Record<string, object> = {
    "ML Engineer": { job_tier: { tier: "bronze", reason: "own_ad_rejected" } }, // first in the server's order
    "Platform Engineer": { job_tier: { tier: "silver", reason: "top_no_level" } },
    "Backend Engineer": { job_tier: { tier: "gold", reason: "new_grad_top" } },
    "Data Engineer": { job_tier: { tier: "silver", reason: "top_a_year" } }, // last in it
  };
  await alter(page, (name) => now[name] ?? null);
  await page.goto(viewer.url);
  await expect(title(page)).toHaveText("Backend Engineer");
  expect(await wholeSession(page)).toEqual(["Backend Engineer", "Data Engineer", "ML Engineer", "Platform Engineer", LONG_TITLE]);
  await page.keyboard.press("j");
  await expect(title(page)).toHaveText("Data Engineer");
  await expect(page.locator(".hero .tier")).toHaveText("Silver Top employer, and the ad asks for about a year of experience");
  await page.keyboard.press("j");
  await expect(title(page)).toHaveText("ML Engineer");
  await expect(page.locator(".hero .tier")).toHaveText("Bronze The employer's own ad for this job asks for something you do not have");
  // The reason is a choice of its own inside silver.
  await page.keyboard.press("f");
  await page.locator(".saved").getByRole("button", { name: "Silver" }).click();
  await page.getByRole("group", { name: "Which silver jobs" }).getByRole("button", { name: /^Top employer, asks for a year/ }).click();
  await page.keyboard.press("Escape");
  expect(await wholeSession(page)).toEqual(["Data Engineer"]);
});

test("the tier filter fits the window at every width, by mouse and by keyboard", async ({ page, viewer }) => {
  await alter(page, (name) => TIER[name] ?? null);
  await page.goto(viewer.url);
  await expect(title(page)).toHaveText("Backend Engineer");
  await page.keyboard.press("f");
  await page.locator(".saved").getByRole("button", { name: "Silver" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("[data-slot=tier]")).toHaveText("silver");
  await expect(page.getByRole("group", { name: "Which silver jobs" })).toBeVisible();
  for (const width of [375, 1000, 1280, 2560]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
  }
  await page.keyboard.press("Escape");
  expect(await wholeSession(page)).toEqual(["Platform Engineer"]);
});

test("the kind of work is read from the server's own titles, and narrows the session", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await page.keyboard.press("f");
  await page.locator("[data-slot=work]").click();
  await page.getByRole("button", { name: /^Back end\s*1$/ }).click();
  await expect(page.locator("[data-slot=work]")).toHaveText("back end work");
  await page.keyboard.press("Escape");
  await expect(title(page)).toHaveText("Backend Engineer");
  await expect(left(page)).toHaveText("1 left");
});

test("with no tier anywhere, nothing on the screen speaks of one", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await expect(page.getByRole("link", { name: /^Gold/ })).toHaveCount(0);
  await page.keyboard.press("f");
  await expect(page.locator("[data-slot=site]")).toBeVisible();
  await expect(page.locator("[data-slot=tier]")).toHaveCount(0);
});
