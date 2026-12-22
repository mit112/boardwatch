import type { Page } from "@playwright/test";

import type { Viewer } from "./server.mjs";
import { expect } from "./viewer";

/* What the specs share about the Jobs screen. Titles and orders are written by hand from the seed
   script; nothing here asks the app what it is about to show. */

export const LONG_TITLE =
  "Senior Staff Principal Distinguished Site Reliability and Platform Infrastructure Engineer, Cloud Data Services and Developer Experience (Remote-Eligible)";
/** The seed's jobs to apply to, in the server's order. */
export const APPLY = ["ML Engineer", "Platform Engineer", LONG_TITLE, "Backend Engineer", "Data Engineer"];
/** Those a check holds, which are set aside. */
export const HELD = ["Review Lane Engineer", "Experience Gate Engineer", "Student Program Engineer"];

export const title = (page: Page) => page.getByRole("heading", { level: 1 });
export const left = (page: Page) => page.locator("[data-left]");

export async function openJobs(page: Page, viewer: Pick<Viewer, "url">): Promise<void> {
  await page.goto(viewer.url);
  await expect(title(page)).toHaveText(APPLY[0] ?? "", { timeout: 15_000 });
}

/** A page or a list behind the header's More menu. */
export async function viaMore(page: Page, name: string | RegExp): Promise<void> {
  await page.getByRole("banner").getByRole("button", { name: "More" }).click();
  await page.getByRole("link", { name }).click();
}

/** Every title of the session, from the full list and back. */
export async function wholeSession(page: Page): Promise<string[]> {
  await page.getByRole("button", { name: /^See all/ }).first().click();
  const rows = page.locator(".every .who b");
  await expect(rows.first()).toBeVisible();
  const found = await rows.allTextContents();
  await page.getByRole("button", { name: "One at a time" }).click();
  return found;
}

export async function api<T>(page: Page, viewer: Pick<Viewer, "origin" | "token">, path: string): Promise<T> {
  const response = await page.request.get(viewer.origin + path, { headers: { Authorization: `Bearer ${viewer.token}` } });
  expect(response.status()).toBe(200);
  return (await response.json()) as T;
}
export const queued = async (page: Page, viewer: Pick<Viewer, "origin" | "token">): Promise<string[]> =>
  (await api<{ rows: { title: string }[] }>(page, viewer, "/api/queue")).rows.map((row) => row.title);

/** Change the server's real answer on its way: the seed gives most jobs the same site, place and pay. */
export async function alter(page: Page, change: (title: string) => object | null): Promise<void> {
  type Row = { title: string };
  await page.route("**/api/queue", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { rows: Row[]; review: Row[] };
    for (const row of [...body.rows, ...body.review]) Object.assign(row, change(row.title) ?? {});
    await route.fulfill({ response, json: body });
  });
}
