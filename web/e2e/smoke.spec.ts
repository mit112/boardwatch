import { APPLY, left, title } from "./jobs";
import { expect, test } from "./viewer";

test("the printed URL opens the queue with the seeded jobs", async ({ page, viewer }) => {
  await page.goto(viewer.url);
  await expect(title(page)).toHaveText(APPLY[0] ?? "");
  await expect(left(page)).toHaveText(`${String(APPLY.length)} left`);
});

test("without the token the API refuses and no job is shown", async ({ page, viewer }) => {
  const refused = page.waitForResponse((r) => r.url().startsWith(`${viewer.origin}/api/`));
  await page.goto(viewer.origin);
  expect((await refused).status()).toBe(401);
  await expect(page.getByRole("alert")).toContainText("The jobs could not be loaded.");
  for (const name of APPLY) await expect(page.getByText(name, { exact: true })).toHaveCount(0);
});
