/*
 * Finding a job in the queue against the real server and store: opening a job by click and by
 * keyboard, search, sort and every filter, the token in the address bar, the odd seeded jobs, and
 * the `javascript:` apply link. Row names and orders are written by hand from the seed script;
 * nothing here asks the app what it is about to show.
 */

import { expect, test } from "./viewer";

import type { Page } from "@playwright/test";

const LONG_TITLE =
  "Senior Staff Principal Distinguished Site Reliability and Platform Infrastructure Engineer, Cloud Data Services and Developer Experience (Remote-Eligible)";

const APPLY_GRID = "No check held these back";
const REVIEW_GRID = "Needs review";

// The seed's two lanes, in the order the server ranks them (score, then the ranker's own order).
const APPLY_TITLES = [
  "ML Engineer",
  "Platform Engineer",
  LONG_TITLE,
  "Backend Engineer",
  "Data Engineer",
];
const REVIEW_TITLES = ["Review Lane Engineer", "Experience Gate Engineer", "Student Program Engineer"];

/** The titles of the rows a grid currently shows, in the order they are shown. */
async function rowTitles(page: Page, gridName: string): Promise<string[]> {
  const rows = await page
    .getByRole("grid", { name: gridName })
    .getByRole("row")
    .evaluateAll((els) =>
      els
        .filter((el) => el.hasAttribute("data-row-id"))
        .map((el) => el.querySelector("button")?.textContent ?? "")
        .map((text) => text.split("Acme ")[0] ?? text),
    );
  return rows;
}

/** The one "Showing X of Y in …" sentence. */
function showing(page: Page) {
  return page.getByRole("status").filter({ hasText: /Showing \d+ of \d+ in/ });
}

/** The job workspace beside the lists. */
function workspace(page: Page) {
  return page.getByRole("complementary", { name: "Job workspace" });
}

/** The "More filters" panel, opened only if it is still shut. */
async function openMoreFilters(page: Page): Promise<void> {
  const board = page.getByRole("combobox", { name: /^Application site/ });
  if (!(await board.isVisible())) {
    await page.getByText("More filters", { exact: true }).click();
    await expect(board).toBeVisible();
  }
}

/**
 * Change one job in the server's real answer. The seed gives every job one work arrangement, one hold
 * reason and one route, so a filter on those would have nothing to leave out.
 */
async function alterJob(page: Page, title: string, patch: object, top: object = {}): Promise<void> {
  type Answer = { rows: { title: string }[]; review: { title: string }[] };
  await page.route("**/api/queue", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as Answer;
    const job = [...body.rows, ...body.review].find((row) => row.title === title);
    if (job === undefined) throw new Error(`the seed has no ${title}`);
    Object.assign(job, patch);
    await route.fulfill({ response, json: { ...body, ...top } });
  });
}

test("opening a job by click shows its own description and evidence from the server", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  await apply.getByRole("button", { name: /Backend Engineer/ }).click();

  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await expect(workspace(page).getByText("Acme a1", { exact: true })).toBeVisible();
  // The seeded body, verbatim, and the requirement the server extracted from it with its quote.
  await expect(
    workspace(page).getByText("Bachelor's degree preferred. We build lovely software in Python."),
  ).toBeVisible();
  await expect(workspace(page).getByText("Check: A degree is preferred")).toBeVisible();
  await expect(workspace(page).getByText("“Bachelor's degree preferred”").first()).toBeVisible();
  await expect(workspace(page).getByText(/^Résumé ready/).first()).toBeVisible();
  await expect(page).toHaveURL(/#\/queue\?lead=\d+$/);
});

test("opening a job by keyboard moves down the list and opens the job it stops on", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  // The first row carries the tab stop; ↓ moves the cursor to the next row (Platform Engineer).
  const firstRow = apply.getByRole("row").filter({ hasText: "ML Engineer" });
  await firstRow.focus();
  await page.keyboard.press("ArrowDown");
  await expect(firstRow).not.toBeFocused();

  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "Platform Engineer", exact: true }),
  ).toBeVisible();
  await expect(
    workspace(page).getByText("Bachelor's degree preferred. We build lovely software in Python."),
  ).toBeVisible();
});

test("a review-lane job shows why it is held, quoting the posting", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  const review = page.getByRole("grid", { name: REVIEW_GRID });
  await expect(review).toBeVisible();

  await review.getByRole("button", { name: /Experience Gate Engineer/ }).click();

  await expect(
    page.getByRole("heading", { name: "Experience Gate Engineer", exact: true }),
  ).toBeVisible();
  // Held as role unconfirmed, and the experience requirement the rules could not confirm, quoted.
  await expect(workspace(page).getByText("Not sure it is your kind of job")).toBeVisible();
  await expect(workspace(page).getByText("Check: At least 3 years of total experience")).toBeVisible();
  await expect(workspace(page).getByText("“3+ years of professional experience”").first()).toBeVisible();
  await expect(
    workspace(page).getByText("We build lovely software. Requires 3+ years of professional experience."),
  ).toBeVisible();
  // Jumping to the evidence marks those very words in the description.
  await workspace(page).getByRole("button", { name: "Show in description" }).click();
  await expect(workspace(page).locator("mark")).toHaveText("3+ years of professional experience");
});

test("a job past its employer's application limit quotes the limit", async ({ page, viewer }) => {
  const limit = "Candidates can apply to a maximum of two positions.";
  const patch = { review_reason: "application_limit_reached", application_limit: limit };
  await alterJob(page, "Review Lane Engineer", patch);
  // The workspace reads its own copy of the job, so that answer carries the same facts.
  await page.route(/\/api\/queue\/\d+$/, async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { row: object };
    await route.fulfill({ response, json: { ...body, row: { ...body.row, ...patch } } });
  });
  await page.goto(viewer.url);
  const review = page.getByRole("grid", { name: REVIEW_GRID });
  await review.getByRole("button", { name: /Review Lane Engineer/ }).click();
  await expect(
    workspace(page).getByText("Employer's application limit reached").first(),
  ).toBeVisible();
  await expect(workspace(page).getByText(`“${limit}”`).first()).toBeVisible();
});

test("search narrows both lanes to the rows it matches, and clearing it restores every row", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  expect(await rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  expect(await rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);

  const search = page.getByRole("searchbox", { name: "Search" });
  await search.fill("backend");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(["Backend Engineer"]);
  await expect(showing(page)).toHaveText("Showing 1 of 8 in All jobs");
  await expect(page.getByText("Backend Engineer", { exact: true })).toBeVisible();
  await expect(page.getByText("ML Engineer", { exact: true })).toHaveCount(0);

  await search.fill("engineer");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");

  await search.fill("");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
});

test("the place filter narrows to jobs listing that place, and clearing restores them", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const place = page.getByRole("searchbox", { name: "Location" });
  await place.fill("Boston");
  // Data Engineer is the one seeded job with no location at all.
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["ML Engineer", "Platform Engineer", LONG_TITLE, "Backend Engineer"]);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);
  await expect(showing(page)).toHaveText("Showing 7 of 8 in All jobs");

  await place.fill("");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
});

test("the work-arrangement filter lists only the modes present and restores on Any", async ({
  page,
  viewer,
}) => {
  await alterJob(page, "Data Engineer", { remote_policy: "onsite" });
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const mode = page.getByRole("combobox", { name: /^Work arrangement/ });
  await expect(mode.locator("option")).toHaveText(["Any", "onsite (1)", "remote (7)"]);

  await mode.selectOption("remote");
  await expect(showing(page)).toHaveText("Showing 7 of 8 in All jobs");
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["ML Engineer", "Platform Engineer", LONG_TITLE, "Backend Engineer"]);

  await mode.selectOption("");
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
});

test("the application-site filter lists the sites present and narrows both lanes", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await openMoreFilters(page);

  const board = page.getByRole("combobox", { name: /^Application site/ });
  await expect(board.locator("option")).toHaveText(["All sites", "boards.test (7)"]);

  await board.selectOption("boards.test");
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["ML Engineer", LONG_TITLE, "Backend Engineer", "Data Engineer"]);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);
  await expect(showing(page)).toHaveText("Showing 7 of 8 in All jobs");

  await board.selectOption("");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
});

test("sorting by title and by company reorders both lanes, and Default order restores them", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const sort = page.getByRole("combobox", { name: /^Sort by/ });
  await sort.selectOption("title:asc");
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["Backend Engineer", "Data Engineer", "ML Engineer", "Platform Engineer", LONG_TITLE]);
  await expect
    .poll(() => rowTitles(page, REVIEW_GRID))
    .toEqual(["Experience Gate Engineer", "Review Lane Engineer", "Student Program Engineer"]);

  await sort.selectOption("company:asc");
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["Backend Engineer", LONG_TITLE, "Data Engineer", "Platform Engineer", "ML Engineer"]);

  await sort.selectOption("rank:asc");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);
});

test("the verdict facet filters both lanes and keeps its counts; REVIEW shows the review lane alone", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await page.getByText("Pipeline counts", { exact: true }).click();

  await page.getByRole("button", { name: /^eligible 5 — show only these$/ }).click();
  await expect(showing(page)).toHaveText("Showing 6 of 8 in All jobs");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(["Experience Gate Engineer"]);
  // The uncertain cell still reads 0, not a number recomputed against the facet just clicked.
  await expect(page.getByRole("button", { name: /^uncertain 0 —/ })).toBeVisible();

  await page.getByRole("button", { name: /^uncertain 0 — show only these$/ }).click();
  await expect(showing(page)).toHaveText("Showing 2 of 8 in All jobs");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual([]);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual([
    "Review Lane Engineer",
    "Student Program Engineer",
  ]);

  await page.getByRole("button", { name: /^review 3 — show only these$/ }).click();
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toHaveCount(0);
  await expect.poll(() => rowTitles(page, REVIEW_GRID)).toEqual(REVIEW_TITLES);
  await expect(showing(page)).toHaveText("Showing 3 of 8 in All jobs");

  await page.getByRole("button", { name: /^review 3 — showing only these/ }).click();
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
});

test("the review-reason facet shows only the held jobs of that reason and takes the apply lane off the page", async ({
  page,
  viewer,
}) => {
  await alterJob(page, "Review Lane Engineer", { review_reason: "role_vetoed" });
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const chip = page.getByRole("button", { name: /^Not sure it is your kind of job 2 —/ });
  await expect(chip).toBeVisible();
  await chip.click();

  await expect
    .poll(() => rowTitles(page, REVIEW_GRID))
    .toEqual(["Experience Gate Engineer", "Student Program Engineer"]);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toHaveCount(0);
  await expect(showing(page)).toHaveText("Showing 2 of 8 in All jobs");

  await chip.click();
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
});

test("the list choice narrows to that list and All jobs restores both lanes", async ({
  page,
  viewer,
}) => {
  await alterJob(
    page,
    "Data Engineer",
    { apply_route: "auto" },
    { apply_routes: { configured: true, problem: null } },
  );
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const hand = page.getByRole("button", { name: /^Apply by hand 7$/ });
  await expect(hand).toBeVisible();
  await expect(page.getByRole("button", { name: /^All jobs 8$/ })).toBeVisible();
  await hand.click();

  await expect(showing(page)).toHaveText("Showing 7 of 7 in Apply by hand");
  await expect(hand).toHaveAttribute("aria-pressed", "true");
  await expect
    .poll(() => rowTitles(page, APPLY_GRID))
    .toEqual(["ML Engineer", "Platform Engineer", LONG_TITLE, "Backend Engineer"]);

  await page.getByRole("button", { name: /^All jobs 8$/ }).click();
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
  await expect(hand).toHaveAttribute("aria-pressed", "false");
});

test("eligibility, the short-description switch and the score floor each narrow the list to nothing here, and Reset restores it", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await openMoreFilters(page);

  // No seeded job clears both checks with a résumé and no flags: the judge never spoke.
  await page.getByRole("combobox", { name: /^Eligibility/ }).selectOption("eligible");
  await expect(showing(page)).toHaveText("Showing 0 of 8 in All jobs");
  await expect(
    page.getByText("Filtering by apply first (both checks eligible, résumé ready, no known flags)."),
  ).toBeVisible();
  await page.getByRole("combobox", { name: /^Eligibility/ }).selectOption("");
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");

  // Every seeded description is very short.
  await page.getByRole("checkbox", { name: "Hide very short descriptions" }).check();
  await expect(showing(page)).toHaveText("Showing 0 of 8 in All jobs");
  await expect(page.getByText(/No job in this list matches\./)).toBeVisible();
  await page.getByRole("checkbox", { name: "Hide very short descriptions" }).uncheck();
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");

  await page.getByRole("spinbutton", { name: "Minimum ranking score" }).fill("999");
  await expect(showing(page)).toHaveText("Showing 0 of 8 in All jobs");
  await page.getByRole("button", { name: "Reset filters" }).click();
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
});

test("the search choice survives a reload in the same tab, and clearing it restores every row", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();

  const search = page.getByRole("searchbox", { name: "Search" });
  await search.fill("ml engineer");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(["ML Engineer"]);

  await page.reload();
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await expect(search).toHaveValue("ml engineer");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(["ML Engineer"]);
  await expect(showing(page)).toHaveText("Showing 1 of 8 in All jobs");

  await search.fill("");
  await expect.poll(() => rowTitles(page, APPLY_GRID)).toEqual(APPLY_TITLES);
  await expect(showing(page)).toHaveText("Showing 8 of 8 in All jobs");
});

test("the open job survives a reload through the URL, and Back and Forward restore the earlier view", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  await apply.getByRole("button", { name: /Backend Engineer/ }).click();
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/#\/queue\?lead=\d+$/);

  await page.reload();
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await expect(workspace(page).getByText("Bachelor's degree preferred. We build lovely software in Python.")).toBeVisible();

  await page.goBack();
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toHaveCount(0);
  await expect(page).toHaveURL(/#\/queue$/);

  await page.goForward();
  await expect(page.getByRole("heading", { name: "Backend Engineer", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/#\/queue\?lead=\d+$/);
});

test("the token leaves the address bar, survives a reload in the same tab, and both spellings work", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  expect(page.url()).not.toContain(viewer.token);
  await expect(page).toHaveURL(`${viewer.origin}/#/queue`);

  await page.reload();
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  expect(page.url()).not.toContain(viewer.token);

  await page.goto(`${viewer.origin}/#token=${viewer.token}`);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await expect(page).toHaveURL(`${viewer.origin}/#/queue`);
  expect(page.url()).not.toContain(viewer.token);
});

test("a wrong token shows the documented message and no job", async ({ page, viewer }) => {
  const refused = page.waitForResponse((r) => r.url().startsWith(`${viewer.origin}/api/`));
  await page.goto(`${viewer.origin}/#wrong-token-value`);
  expect((await refused).status()).toBe(401);

  const alert = page.getByRole("alert");
  await expect(alert).toBeVisible();
  await expect(alert).toContainText("The jobs could not be loaded.");
  await expect(alert).toContainText(
    "Not authorised. Re-open the URL the CLI printed — it carries the token.",
  );
  await expect(page.getByRole("grid")).toHaveCount(0);
  await expect(page.getByText("Backend Engineer", { exact: true })).toHaveCount(0);
  expect(page.url()).not.toContain("wrong-token-value");
});

test("a job with no location says so in its workspace", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  await apply.getByRole("button", { name: /Data Engineer/ }).click();
  await expect(page.getByRole("heading", { name: "Data Engineer", exact: true })).toBeVisible();
  await expect(workspace(page).getByText("Location not listed")).toBeVisible();
  await expect(workspace(page).getByText("Acme a3", { exact: true })).toBeVisible();
});

test("a very long title is shown whole in the workspace", async ({
  page,
  viewer,
}) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  await apply.getByRole("button", { name: /Senior Staff Principal/ }).click();
  await expect(page.getByRole("heading", { name: LONG_TITLE, exact: true })).toBeVisible();
  await expect(workspace(page).getByText("Bachelor's degree preferred.")).toBeVisible();
});

test("a job with no résumé says so in its row and in its workspace", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  const row = apply.getByRole("row").filter({ hasText: "ML Engineer" });
  await expect(row.getByText("No résumé built")).toBeVisible();

  await apply.getByRole("button", { name: /ML Engineer/ }).click();
  await expect(page.getByRole("heading", { name: "ML Engineer", exact: true })).toBeVisible();
  await expect(workspace(page).getByText("No résumé file was built for this job")).toBeVisible();
  await expect(workspace(page).getByText("Résumé ready")).toHaveCount(0);
});

test("a closed posting is counted, not listed", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid", { name: APPLY_GRID })).toBeVisible();
  await expect(page.getByRole("grid", { name: REVIEW_GRID })).toBeVisible();

  await expect(page.getByText("Closed Engineer", { exact: true })).toHaveCount(0);
  await page.getByText("Pipeline counts", { exact: true }).click();
  await expect(page.getByText("closed", { exact: true }).locator("..")).toHaveText(/^closed\n?1$/);
});

test("the javascript apply link opens no page and runs no script, by key or by click", async ({
  page,
  viewer,
}) => {
  const opened: string[] = [];
  const dialogs: string[] = [];
  page.on("popup", (popup) => {
    opened.push(popup.url());
  });
  page.on("dialog", (dialog) => {
    dialogs.push(`${dialog.type()}: ${dialog.message()}`);
    void dialog.dismiss();
  });

  await page.goto(viewer.url);
  const apply = page.getByRole("grid", { name: APPLY_GRID });
  await expect(apply).toBeVisible();

  await apply.getByRole("button", { name: /Platform Engineer/ }).click();
  await expect(page.getByRole("heading", { name: "Platform Engineer", exact: true })).toBeVisible();
  const pane = workspace(page);
  await expect(pane.getByRole("link", { name: /Open application/ })).toHaveCount(0);
  await expect(pane.getByText("No application link")).toBeVisible();
  await expect(pane.getByText(/Not an http\(s\) address/)).toBeVisible();

  // The row's `o` key, with the row focused as a keyboard reader leaves it.
  await page.keyboard.press("Escape");
  const row = apply.getByRole("row").filter({ hasText: "Platform Engineer" });
  await row.focus();
  const pagesBefore = page.context().pages().length;
  await page.keyboard.press("o");
  await expect(page.getByRole("status").filter({ hasText: "No usable apply link" })).toBeVisible();
  expect(page.context().pages().length).toBe(pagesBefore);
  expect(opened).toEqual([]);
  expect(dialogs).toEqual([]);

  // Every apply control on the job: there is only the inert text; clicking it does nothing.
  await apply.getByRole("button", { name: /Platform Engineer/ }).click();
  await expect(page.getByRole("heading", { name: "Platform Engineer", exact: true })).toBeVisible();
  await pane.getByText("No application link").click();
  expect(page.context().pages().length).toBe(pagesBefore);
  expect(opened).toEqual([]);
  expect(dialogs).toEqual([]);
  await expect(page.getByRole("heading", { name: "Platform Engineer", exact: true })).toBeVisible();
  await expect(pane.getByText("Bachelor's degree preferred.")).toBeVisible();
});
