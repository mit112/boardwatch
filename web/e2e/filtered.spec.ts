/*
 * The Filtered out page in a real browser. The seeded store has no filtered-out job, so the list
 * and the job's text are answered here; nothing is written.
 */
import { expect, test } from "./viewer";

const QUOTE = "must be authorized to work in the United States";
const PARAGRAPH =
  "We are growing a small team that values careful work, kind review and steady communication. ";
const BODY = [
  ...Array.from({ length: 40 }, (_, i) => `Paragraph ${String(i + 1)}. ${PARAGRAPH.repeat(3)}`),
  `Applicants ${QUOTE}.`,
  ...Array.from({ length: 8 }, () => PARAGRAPH.repeat(3)),
].join("\n\n");

const ROW = {
  posting_id: 9001,
  job_id: 8001,
  title: "Backend Engineer",
  company: "Globex",
  location: "Austin, TX",
  remote_policy: null,
  posted_days: 2,
  first_seen: "2026-12-01T12:00:00+00:00",
  apply_url: "https://careers.example.test/apply",
  delivered_run_id: 1,
  judge_verdict: "eligible",
  pdf_available: false,
  disputed: false,
};

test("the quote that filtered a job is marked and brought into view, without moving focus", async ({
  page,
  viewer,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/rejected", (route) =>
    route.fulfill({
      json: { rows: [ROW], counts: { total: 1, gate_eligible: 1, disputed: 0 } },
    }),
  );
  await page.route(/\/api\/queue\/9001$/, (route) =>
    route.fulfill({
      json: {
        row: { ...ROW, locations: ["Austin, TX"], verdict: "ineligible", status: "open" },
        jd_body: BODY,
        board_target: null,
        requirements: [
          {
            requirement: "The applicant must be authorized to work in the United States",
            covered: false,
            rule: "work_auth:us_authorization_required",
            disposition: "unmet",
            profile_field: "facts.work_auth",
            quote: QUOTE,
            rationale: null,
          },
        ],
      },
    }),
  );

  await page.goto(viewer.url);
  await page.getByRole("link", { name: "Filtered out", exact: true }).click();

  const mark = page.locator("mark", { hasText: QUOTE });
  await expect(mark).toBeVisible();
  await expect(mark).toBeInViewport();
  // The whole panel is not the thing that scrolled: the text's own scroller moved.
  const scrolled = await page.evaluate(() => {
    const box = document.querySelector("[data-job-text]")?.closest<HTMLElement>(".overflow-auto");
    return box === null || box === undefined ? -1 : box.scrollTop;
  });
  expect(scrolled).toBeGreaterThan(0);
  // Focus stayed where it was: on the page, not pulled into the record.
  const inRecord = await page.evaluate(
    () => document.getElementById("filtered-record")?.contains(document.activeElement) ?? true,
  );
  expect(inRecord).toBe(false);

  const why = page.getByRole("region", { name: "Why it was filtered out" });
  await expect(why.getByText("Not met")).toBeVisible();
  await expect(why.getByText(`“${QUOTE}”`)).toBeVisible();
});
