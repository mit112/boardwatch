import { expect, test } from "./viewer";

test("the printed URL opens the queue with the seeded jobs", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(page.getByRole("grid").getByText("Backend Engineer", { exact: true })).toBeVisible();
});

test("without the token the API refuses and no job is shown", async ({ page, viewer }) => {
  const refused = page.waitForResponse((r) => r.url().startsWith(`${viewer.origin}/api/`));
  await page.goto(viewer.origin);
  expect((await refused).status()).toBe(401);
  await expect(page.getByText("Backend Engineer", { exact: true })).toHaveCount(0);
});
