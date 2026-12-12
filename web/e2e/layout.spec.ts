/*
 * Real-browser layout, focus and theme over the seeded store: horizontal overflow, the
 * roomy header limit, the narrow sheet's inertness and focus, toast focus, and reduced motion.
 */
import type { Page } from "@playwright/test";

import { expect, test } from "./viewer";
import type { Viewer } from "./server.mjs";

const VIEWPORTS = [
  { width: 375, height: 812 },
  { width: 640, height: 450 },
  { width: 1280, height: 800 },
] as const;

interface QueueTitles {
  rows: { title: string }[];
}

function backendRow(page: Page) {
  return page.getByRole("row").filter({ hasText: "Backend Engineer" });
}

function rowTitled(page: Page, title: string) {
  return page.getByRole("row").filter({ hasText: title });
}

async function gotoQueue(page: Page, viewer: Viewer): Promise<void> {
  await page.goto(viewer.url);
  await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
  await expect(backendRow(page)).toBeVisible();
}

async function openJob(page: Page, title: string): Promise<void> {
  await rowTitled(page, title).getByText(title, { exact: true }).click();
  await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
}

async function queueTitles(page: Page, viewer: Viewer): Promise<string[]> {
  const response = await page.request.get(`${viewer.origin}/api/queue`, {
    headers: { Authorization: `Bearer ${viewer.token}` },
  });
  expect(response.ok()).toBe(true);
  const queue = (await response.json()) as QueueTitles;
  return queue.rows.map((row) => row.title);
}

test("no page scrolls sideways at phone, zoomed and desktop widths", async ({ page, viewer }) => {
  const tabs = [
    { tab: "Jobs", heading: "Jobs" },
    { tab: "Applied", heading: "Applied" },
    { tab: "Filtered out", heading: "Filtered out" },
    { tab: "Runs", heading: "Runs" },
  ];
  for (const viewport of VIEWPORTS) {
    await page.setViewportSize(viewport);
    await gotoQueue(page, viewer);
    for (const { tab, heading } of tabs) {
      if (tab !== "Jobs") {
        await page.getByRole("button", { name: tab, exact: true }).click();
        await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible();
      }
      const widths = await page.evaluate(() => ({
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
      }));
      expect(widths.scrollWidth, `${tab} at ${String(viewport.width)}px`).toBeLessThanOrEqual(
        widths.clientWidth,
      );
    }
  }
});

test("the header sticks only at or above 42rem by 34rem", async ({ page, viewer }) => {
  const cases = [
    { width: 1280, height: 800, sticks: true },
    { width: 672, height: 544, sticks: true },
    { width: 671, height: 800, sticks: false },
    { width: 1024, height: 543, sticks: false },
  ];
  for (const { width, height, sticks } of cases) {
    await page.setViewportSize({ width, height });
    await gotoQueue(page, viewer);
    const rect = await page.evaluate(() => {
      window.scrollTo(0, document.documentElement.scrollHeight);
      const box = document.querySelector("header")?.getBoundingClientRect();
      return box === undefined
        ? null
        : { top: box.top, bottom: box.bottom, height: box.height, scrollY: window.scrollY };
    });
    if (rect === null) throw new Error("no header to measure");
    // The page must actually have scrolled past the header, or both answers look the same.
    expect(rect.scrollY, `${String(width)}x${String(height)} scroll`).toBeGreaterThan(rect.height);
    if (sticks) {
      expect(rect.top, `${String(width)}x${String(height)} stuck at the top`).toBe(0);
    } else {
      expect(rect.bottom, `${String(width)}x${String(height)} scrolled away`).toBeLessThanOrEqual(0);
    }
  }
});

test("at 375 a job is a modal dialog that traps focus and returns it to its row", async ({
  page,
  viewer,
}) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await gotoQueue(page, viewer);

  const row = backendRow(page);
  await row.focus();
  await expect(row).toBeFocused();
  await page.keyboard.press("Enter");

  const dialog = page.getByRole("dialog", { name: "Backend Engineer", exact: true });
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await expect(dialog).toBeFocused();

  // The page behind the sheet cannot take focus or a click.
  expect(await page.getByRole("banner").evaluate((el) => (el as HTMLElement).inert)).toBe(true);
  expect(await row.evaluate((el) => el.closest("[inert]") !== null)).toBe(true);

  const insideDialog = (): Promise<boolean> =>
    page.evaluate(() => {
      const pane = document.querySelector('[role="dialog"]');
      return pane !== null && pane.contains(document.activeElement);
    });
  const focusedLabel = (): Promise<string> =>
    page.evaluate(() => {
      const active = document.activeElement;
      return active?.getAttribute("aria-label") ?? active?.textContent?.trim().slice(0, 48) ?? "";
    });

  const forward = new Set<string>();
  for (let step = 0; step < 10; step++) {
    await page.keyboard.press("Tab");
    expect(await insideDialog(), `Tab ${String(step)} stays in the dialog`).toBe(true);
    forward.add(await focusedLabel());
  }
  expect(forward.size).toBeGreaterThanOrEqual(3);

  const backward = new Set<string>();
  for (let step = 0; step < 8; step++) {
    await page.keyboard.press("Shift+Tab");
    expect(await insideDialog(), `Shift+Tab ${String(step)} stays in the dialog`).toBe(true);
    backward.add(await focusedLabel());
  }
  expect(backward.size).toBeGreaterThanOrEqual(3);

  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(row).toBeFocused();
});

test("Tab past either end of the dialog never reaches the page behind it", async ({ page, viewer }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await gotoQueue(page, viewer);
  await backendRow(page).getByText("Backend Engineer", { exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Backend Engineer", exact: true });
  await expect(dialog).toBeFocused();

  // `inert` contains focus the way a native modal does: past the last control it goes to the
  // browser's own buttons, which the page sees as <body>, and never to a control behind the dialog.
  const behind = (): Promise<boolean> =>
    page.evaluate(() => {
      const active = document.activeElement;
      return active !== document.body && active?.closest('[role="dialog"]') === null;
    });
  await dialog.getByText("More", { exact: true }).focus();
  for (let step = 0; step < 4; step++) {
    await page.keyboard.press("Tab");
    expect(await behind(), `Tab ${String(step)}`).toBe(false);
  }
  await dialog.getByRole("button", { name: "Back to list" }).focus();
  for (let step = 0; step < 4; step++) {
    await page.keyboard.press("Shift+Tab");
    expect(await behind(), `Shift+Tab ${String(step)}`).toBe(false);
  }
});

test("at 1280 a job opens beside the list and the list stays usable", async ({ page, viewer }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await gotoQueue(page, viewer);
  await openJob(page, "Backend Engineer");

  const workspace = page.getByRole("complementary", { name: "Job workspace" });
  await expect(workspace).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  const workspaceBox = await workspace.boundingBox();
  const listBox = await page
    .getByRole("grid")
    .filter({ hasText: "Backend Engineer" })
    .boundingBox();
  if (workspaceBox === null || listBox === null) throw new Error("no box to compare");
  expect(workspaceBox.x).toBeGreaterThan(listBox.x + listBox.width);

  await openJob(page, "Data Engineer");
  await expect(workspace.getByRole("heading", { name: "Data Engineer", exact: true })).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("a focused list row is never under the header, moving down or up", async ({ page, viewer }) => {
  for (const viewport of [
    { width: 640, height: 450 },
    // The shortest size where the header sticks, so going back UP the list runs rows into it.
    { width: 700, height: 545 },
    { width: 1280, height: 800 },
  ]) {
    await page.setViewportSize(viewport);
    await gotoQueue(page, viewer);
    await rowTitled(page, "ML Engineer").focus();

    const seen = new Set<string>();
    const steps = [...Array<string>(4).fill("ArrowDown"), ...Array<string>(4).fill("ArrowUp")];
    for (const [index, key] of steps.entries()) {
      // From the bottom of the page, every row above is hidden until focus brings it back.
      if (index === 4) await page.evaluate(() => { window.scrollTo(0, document.documentElement.scrollHeight); });
      await page.keyboard.press(key);
      const state = await page.evaluate(() => {
        const active = document.activeElement;
        const header = document.querySelector("header");
        if (active === null || header === null) throw new Error("no row or no header");
        return {
          role: active.getAttribute("role"),
          id: active.getAttribute("data-row-id") ?? "",
          top: active.getBoundingClientRect().top,
          headerBottom: header.getBoundingClientRect().bottom,
        };
      });
      expect(state.role).toBe("row");
      expect(state.top, `${key} to ${state.id} at ${String(viewport.width)}px`).toBeGreaterThanOrEqual(
        state.headerBottom,
      );
      seen.add(state.id);
    }
    expect(seen.size).toBe(5);
  }
});

async function pageIsDark(page: Page): Promise<boolean> {
  const background = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  return contrastRatio("rgb(255, 255, 255)", background) > 10;
}

test("choosing dark survives a reload against a light system", async ({ page, viewer }) => {
  await page.emulateMedia({ colorScheme: "light" });
  await gotoQueue(page, viewer);
  expect(await pageIsDark(page)).toBe(false);

  const toggle = page.getByRole("button", { name: "Dark theme" });
  await expect(toggle).toHaveAttribute("aria-pressed", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  expect(
    await page.evaluate(() => document.documentElement.getAttribute("data-theme")),
  ).toBe("dark");
  expect(await pageIsDark(page)).toBe(true);

  await page.reload();
  await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Dark theme" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  expect(
    await page.evaluate(() => document.documentElement.getAttribute("data-theme")),
  ).toBe("dark");
  expect(await pageIsDark(page)).toBe(true);
});

test("with no choice the page follows a dark system preference", async ({ page, viewer }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await gotoQueue(page, viewer);
  expect(
    await page.evaluate(() => document.documentElement.getAttribute("data-theme")),
  ).toBeNull();
  expect(await pageIsDark(page)).toBe(true);
});

function parseRgb(value: string): [number, number, number] {
  const parts = value.match(/\d+(?:\.\d+)?/g);
  if (parts === null || parts.length < 3) throw new Error(`not an rgb colour: ${value}`);
  return [Number(parts[0]), Number(parts[1]), Number(parts[2])];
}

function contrastRatio(foreground: string, background: string): number {
  const luminance = (rgb: [number, number, number]): number => {
    const channel = (value: number): number => {
      const scaled = value / 255;
      return scaled <= 0.03928 ? scaled / 12.92 : ((scaled + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
  };
  const first = luminance(parseRgb(foreground));
  const second = luminance(parseRgb(background));
  const lighter = Math.max(first, second);
  const darker = Math.min(first, second);
  return (lighter + 0.05) / (darker + 0.05);
}

test("body and muted text clear 4.5 on the page background in both themes", async ({
  page,
  viewer,
}) => {
  await gotoQueue(page, viewer);
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.reload();
    await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();

    const background = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    const bodyText = await page
      .getByRole("heading", { name: "Jobs", exact: true })
      .evaluate((el) => getComputedStyle(el).color);
    const mutedText = await backendRow(page)
      .getByText("Boston, MA · remote", { exact: true })
      .evaluate((el) => getComputedStyle(el).color);

    expect(mutedText, `${scheme}: muted is its own colour`).not.toBe(bodyText);
    expect(contrastRatio(bodyText, background), `${scheme} body contrast`).toBeGreaterThanOrEqual(
      4.5,
    );
    expect(contrastRatio(mutedText, background), `${scheme} muted contrast`).toBeGreaterThanOrEqual(
      4.5,
    );
  }
});

test("after a toast's Undo, focus lands on the main region and the row is back", async ({
  page,
  viewer,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await gotoQueue(page, viewer);
  expect(await queueTitles(page, viewer)).toContain("Backend Engineer");

  await openJob(page, "Backend Engineer");
  const workspace = page.getByRole("complementary", { name: "Job workspace" });
  await workspace.getByRole("button", { name: "Skip" }).click();

  const undo = page.getByRole("button", { name: "Undo", exact: true });
  await expect(undo).toBeVisible();
  expect(await queueTitles(page, viewer)).not.toContain("Backend Engineer");

  const unskipped = page.waitForResponse(
    (r) => r.request().method() === "POST" && r.url().endsWith("/unskip"),
  );
  await undo.click();
  expect((await unskipped).ok()).toBe(true);
  await expect(undo).toHaveCount(0);
  await expect(page.getByRole("main")).toBeFocused();
  expect(await page.evaluate(() => document.activeElement?.id ?? null)).toBe("view");

  expect(await queueTitles(page, viewer)).toContain("Backend Engineer");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
  await expect(backendRow(page)).toBeVisible();
});

test("after a toast's Dismiss, focus lands on the main region and the skip stands", async ({
  page,
  viewer,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await gotoQueue(page, viewer);

  await openJob(page, "Data Engineer");
  const workspace = page.getByRole("complementary", { name: "Job workspace" });
  await workspace.getByRole("button", { name: "Skip" }).click();

  const dismiss = page.getByRole("button", { name: "Dismiss", exact: true });
  await expect(dismiss).toBeVisible();
  expect(await queueTitles(page, viewer)).not.toContain("Data Engineer");

  await dismiss.click();
  await expect(dismiss).toHaveCount(0);
  await expect(page.getByRole("main")).toBeFocused();
  expect(await page.evaluate(() => document.activeElement?.id ?? null)).toBe("view");

  expect(await queueTitles(page, viewer)).not.toContain("Data Engineer");
  await page.reload();
  await expect(page.getByRole("heading", { name: "Jobs", exact: true })).toBeVisible();
  await expect(rowTitled(page, "Data Engineer")).toHaveCount(0);
});

test("with reduced motion, opening and closing a job runs no animation over 1ms", async ({
  page,
  viewer,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.setViewportSize({ width: 375, height: 812 });
  await gotoQueue(page, viewer);
  expect(
    await page.evaluate(() => matchMedia("(prefers-reduced-motion: reduce)").matches),
  ).toBe(true);

  const durationsMs = (): Promise<number[]> =>
    page.evaluate(() =>
      document
        .getAnimations()
        .filter((a): a is CSSAnimation => a instanceof CSSAnimation)
        .map((a) => Number(a.effect?.getTiming().duration ?? 0)),
    );
  const calm = async (): Promise<void> => {
    await expect
      .poll(() =>
        page.evaluate(
          () =>
            document
              .getAnimations()
              .filter(
                (a) =>
                  a.playState === "running" &&
                  Number(a.effect?.getTiming().duration ?? 0) > 1,
              ).length,
        ),
      )
      .toBe(0);
    const durations = await durationsMs();
    expect(durations.length).toBeGreaterThan(0);
    for (const duration of durations) {
      expect(duration).toBeLessThanOrEqual(1);
    }
  };

  await calm();
  await backendRow(page).getByText("Backend Engineer", { exact: true }).click();
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await calm();

  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await calm();
});
