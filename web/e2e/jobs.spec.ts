import { createServer } from "./hostile.mjs";
import { APPLY, HELD, LONG_TITLE, alter, api, left, openJobs, queued, title, viaMore, wholeSession } from "./jobs";
import { expect, test } from "./viewer";

/*
 * The Jobs screen in a real browser, over the real server and store: what is written, what survives a
 * reload, where the cursor is, and what only a browser can tell (layout, themes, windows).
 */

interface Applied { rows: { posting_id: number | null; status: string; title: string | null }[] }
const applied = async (page: Parameters<typeof api>[0], viewer: Parameters<typeof api>[1], name: string) =>
  (await api<Applied>(page, viewer, "/api/applied")).rows.filter((row) => row.title === name);

test("the session holds the server's jobs in its order, and those held are apart", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await expect(left(page)).toHaveText(`${String(APPLY.length)} left`);
  expect(await wholeSession(page)).toEqual(APPLY);
  await viaMore(page, /^Set aside/);
  await expect(left(page)).toHaveText(`${String(HELD.length)} left`);
  expect(await wholeSession(page)).toEqual(HELD);
  // Why it is held, in words, above the buttons.
  await expect(page.locator(".warn").first()).toBeVisible();
  await page.getByRole("button", { name: "Back to the jobs to apply to" }).click();
  await expect(title(page)).toHaveText(APPLY[0] ?? "");
  // The one closed job of the seed is nowhere.
  await expect(page.getByText("Closed Engineer")).toHaveCount(0);
});

test("recording writes one application, survives a reload, and Undo withdraws it", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await expect(page.getByText("1 applied today")).toBeVisible();
  const writes: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST") writes.push(new URL(request.url()).pathname);
  });
  await page.evaluate(() => {
    // The double press a reader makes; a real second one would wait for the first to finish.
    for (let i = 0; i < 2; i += 1) window.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true }));
  });
  await expect(title(page)).toHaveText(APPLY[1] ?? "");
  await expect(page.getByText("2 applied today")).toBeVisible();
  expect(writes).toHaveLength(1);
  expect((await applied(page, viewer, "ML Engineer")).map((row) => row.status)).toEqual(["applied"]);
  await page.reload();
  await expect(title(page)).toHaveText(APPLY[1] ?? "");
  await expect(left(page)).toHaveText("4 left");

  await page.keyboard.press("a");
  await expect(title(page)).toHaveText(LONG_TITLE);
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(title(page)).toHaveText("Platform Engineer");
  await expect(title(page)).toBeFocused();
  expect((await applied(page, viewer, "Platform Engineer")).map((row) => row.status)).toEqual(["withdrawn"]);
  await expect(page.getByText("2 applied today")).toBeVisible();
});

/** Keys pressed faster than the browser draws: all of them before the first one's cross-fade starts. */
const pressAtOnce = (page: Parameters<typeof api>[0], keys: string) =>
  page.evaluate((all) => {
    for (const key of all) window.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  }, keys);

test("keys pressed at once each act on the job the one before them left", async ({ page, viewer }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  await openJobs(page, viewer);
  // The control: with no cross-fade in this browser, these tests would prove nothing.
  expect(await page.evaluate(() => typeof document.startViewTransition)).toBe("function");

  await pressAtOnce(page, "jj");
  await expect(title(page)).toHaveText(LONG_TITLE);
  await pressAtOnce(page, "kk");
  await expect(title(page)).toHaveText("ML Engineer");

  // Past the first job, then skip: the second is the one skipped, never the one just left.
  await pressAtOnce(page, "js");
  await expect(title(page)).toHaveText(LONG_TITLE);
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY.filter((name) => name !== "Platform Engineer"));

  // Two put off are both put off, in that order.
  await pressAtOnce(page, "ll");
  await expect(title(page)).toHaveText("Data Engineer");
  expect(await wholeSession(page)).toEqual(["ML Engineer", "Data Engineer", LONG_TITLE, "Backend Engineer"]);
  expect(errors).toEqual([]);
});

test("a press on a button straight after a key acts on the job the key went to", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await page.evaluate(() => {
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "j", bubbles: true, cancelable: true }));
    [...document.querySelectorAll<HTMLButtonElement>(".acts button")].find((button) => button.textContent?.startsWith("Skip"))?.click();
  });
  await expect(title(page)).toHaveText(LONG_TITLE);
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY.filter((name) => name !== "Platform Engineer"));
});

test("a refused write puts the job back, says so, and writes nothing", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await page.route("**/api/queue/*/applied", (route) => route.abort());
  await page.keyboard.press("a");
  await expect(page.getByText(/Could not record the application for Acme a5\. Nothing was saved/)).toBeVisible();
  await expect(left(page)).toHaveText("5 left");
  expect(await applied(page, viewer, "ML Engineer")).toEqual([]);
});

test("skipping, putting off and several at once, with the server agreeing each time", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  await page.keyboard.press("l");
  await expect(title(page)).toHaveText("Platform Engineer");
  expect(await wholeSession(page)).toEqual([...APPLY.slice(1), "ML Engineer"]);
  await page.getByRole("button", { name: "Skip", exact: true }).click();
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY.filter((name) => name !== "Platform Engineer"));
  await page.keyboard.press("z");
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY);
  await expect(title(page)).toHaveText("Platform Engineer");

  await page.getByRole("button", { name: "See all", exact: true }).click();
  await page.getByRole("checkbox", { name: /^Pick Platform Engineer/ }).check();
  await page.getByRole("checkbox", { name: /^Pick Data Engineer/ }).click({ modifiers: ["Shift"] });
  await page.getByRole("button", { name: "Skip 4 jobs" }).click();
  await expect.poll(() => queued(page, viewer)).toEqual(["ML Engineer"]);
  // The first skip's message may still be up, spent: the newest is the one meant.
  await page.getByRole("button", { name: "Undo" }).last().click();
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY);
  await expect(page.getByRole("checkbox")).toHaveCount(5);
});

test("z pressed before the skip is answered undoes it once it is", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  let release = (): void => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  // The server writes at once; only its answer is late.
  await page.route("**/api/queue/*/skipped", async (route) => {
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  await page.keyboard.press("s");
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY.filter((name) => name !== "ML Engineer"));
  await page.keyboard.press("z");
  await expect(page.getByText("It will be undone as soon as it is saved")).toBeVisible();
  release();
  await expect.poll(() => queued(page, viewer)).toEqual(APPLY);
  await expect(title(page)).toHaveText("ML Engineer");
});

test("Undo of several leaves out a job applied to in another window since, and names it", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  const { rows } = await api<{ rows: { posting_id: number; title: string }[] }>(page, viewer, "/api/queue");
  const backend = rows.find((row) => row.title === "Backend Engineer")?.posting_id ?? 0;
  await page.getByRole("button", { name: "See all", exact: true }).click();
  await page.getByRole("checkbox", { name: /^Pick Platform Engineer/ }).check();
  await page.getByRole("checkbox", { name: /^Pick Data Engineer/ }).click({ modifiers: ["Shift"] });
  await page.getByRole("button", { name: "Skip 4 jobs" }).click();
  await expect.poll(() => queued(page, viewer)).toEqual(["ML Engineer"]);
  const elsewhere = await page.request.post(`${viewer.origin}/api/queue/${String(backend)}/applied`, {
    headers: { Authorization: `Bearer ${viewer.token}`, Origin: viewer.origin },
  });
  expect(elsewhere.ok()).toBe(true);
  await page.getByRole("button", { name: "Undo" }).last().click();
  await expect(page.getByText("Could not bring back 1 job, decided elsewhere or closed since: Backend Engineer.")).toBeVisible();
  expect(await queued(page, viewer)).toEqual(APPLY.filter((name) => name !== "Backend Engineer"));
  await expect(page.getByRole("checkbox")).toHaveCount(4);
});

test("a session in any mix holds exactly what it says, over a reload too", async ({ page, viewer }) => {
  const pay = (high: number) => ({ pay: { low: 50_000, high, period: "year", sign: "$" } });
  await alter(page, (name) =>
    name === "ML Engineer" ? { apply_url: "https://a.wd1.myworkdayjobs.com/1", ...pay(150_000) }
    : name === "Backend Engineer" ? { apply_url: "https://a.wd1.myworkdayjobs.com/2", ...pay(90_000) }
    : name === "Data Engineer" ? { apply_url: "https://a.wd1.myworkdayjobs.com/3", pay: null }
    : { apply_url: "https://a.oraclecloud.com/1", ...pay(200_000) },
  );
  await openJobs(page, viewer);
  await page.keyboard.press("f");
  await page.getByRole("button", { name: "Workday", exact: true }).click();
  await page.getByRole("button", { name: "anything", exact: true }).click();
  await page.getByRole("button", { name: /^\$120k or more/ }).last().click();
  await expect(page.getByRole("button", { name: "Start with 1 job" })).toBeVisible();
  await expect(page.locator("[data-blind=pay]")).toContainText("1 job left out because we found no pay range in it.");
  await page.getByRole("button", { name: "Include it" }).click();
  await page.keyboard.press("Escape");
  await expect(title(page)).toHaveText("ML Engineer");
  expect(await wholeSession(page)).toEqual(["ML Engineer", "Data Engineer"]);
  await page.reload();
  await expect(left(page)).toHaveText("2 left");
  await expect(page.getByRole("button", { name: "Workday · $120k or more or not listed" })).toBeVisible();
});

test("a job shows its text and what a check read, and the address brings it back", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  for (let i = 0; i < 3; i += 1) await page.keyboard.press("j");
  await expect(title(page)).toHaveText("Backend Engineer");
  await expect(page.getByText("We build lovely software in Python.").first()).toBeVisible();
  await page.reload();
  await expect(title(page)).toHaveText("Backend Engineer");
  // The full text, with the check's words marked in it.
  await viaMore(page, /^Set aside/);
  await page.keyboard.press("j");
  await expect(title(page)).toHaveText("Experience Gate Engineer");
  await page.getByRole("button", { name: "Read the full job" }).click();
  await expect(page.locator("mark").first()).toHaveText(/3\+ years of professional experience/);
});

test("the form opens beside, is used again, and cannot steer this page", async ({ page, viewer, context }) => {
  const forms = await createServer(viewer.origin);
  try {
    let n = 0;
    await alter(page, () => ({ apply_url: `${forms.origin}/job/${String((n += 1))}` }));
    await openJobs(page, viewer);
    const before = page.url();

    // The control: opened straight from this page, the same form does send it elsewhere.
    const probe = await context.newPage();
    await probe.goto(`${viewer.origin}/favicon.svg`);
    await Promise.all([probe.waitForURL(/pwned/), probe.evaluate((url) => { window.open(url, "_blank"); }, `${forms.origin}/job/0`)]);
    for (const other of context.pages()) if (other !== page) await other.close();

    const opened = context.waitForEvent("page");
    await page.getByRole("button", { name: "Apply", exact: true }).click();
    const form = await opened;
    await form.waitForURL(/\/job\/\d+$/);
    await form.waitForTimeout(500);
    expect(page.url()).toBe(before);
    await expect(page.getByRole("button", { name: "I applied" })).toBeVisible();
    await expect(page.getByText("Opened beside this window. Nothing is recorded yet")).toBeVisible();
    expect(await applied(page, viewer, "ML Engineer")).toEqual([]);

    const first = form.url();
    await page.keyboard.press("j");
    await page.keyboard.press("o");
    await expect.poll(() => form.url()).not.toBe(first);
    expect(context.pages()).toHaveLength(2);

    // One tab, used again.
    await form.close();
    await page.getByRole("button", { name: "View" }).click();
    await page.getByRole("radio", { name: "In one tab, used again for each job" }).check();
    await page.keyboard.press("Escape");
    const tab = context.waitForEvent("page");
    await page.keyboard.press("o");
    await (await tab).waitForLoadState();
    await page.keyboard.press("j");
    await page.keyboard.press("o");
    await page.waitForTimeout(500);
    expect(context.pages()).toHaveLength(2);
    expect(page.url()).toContain(viewer.origin);
  } finally {
    await forms.stop();
  }
});

test("the frame the form is opened from is there before the first press", async ({ page, viewer }) => {
  // Made during the press, it may open nothing: Ardia blocked the first form of every page load. This
  // browser blocks no window, so it can only show the frame in place.
  await openJobs(page, viewer);
  await expect(page.locator("body > iframe")).toHaveCount(1);
  await page.keyboard.press("o");
  await expect(page.getByRole("button", { name: "I applied" })).toBeVisible();
  await expect(page.locator("body > iframe")).toHaveCount(1);
});

test("a javascript: link opens nothing and runs nothing", async ({ page, viewer }) => {
  const dialogs: string[] = [];
  page.on("dialog", (dialog) => {
    dialogs.push(dialog.message());
    void dialog.dismiss();
  });
  await openJobs(page, viewer);
  await page.keyboard.press("j");
  await expect(title(page)).toHaveText("Platform Engineer");
  await page.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(page.getByText("This job has no link to a form")).toBeVisible();
  expect(page.context().pages()).toHaveLength(1);
  expect(dialogs).toEqual([]);
});

for (const size of [{ width: 2560, height: 1300 }, { width: 1280, height: 1340 }, { width: 640, height: 450 }, { width: 375, height: 812 }]) {
  test(`every screen fits ${String(size.width)} px, with the longest title`, async ({ page, viewer }) => {
    await page.setViewportSize(size);
    await openJobs(page, viewer);
    const sideways = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    const down = () => page.evaluate(() => document.documentElement.scrollHeight - document.documentElement.clientHeight);
    for (let i = 0; i < 2; i += 1) await page.keyboard.press("j");
    await expect(title(page)).toHaveText(LONG_TITLE);
    const cut = await page.locator(".acts button, .facts > *").evaluateAll((all) =>
      all.filter((el) => el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).display !== "inline").map((el) => el.textContent));
    expect(cut).toEqual([]);
    await expect(page.getByRole("complementary", { name: "Up next" })).toHaveCount(size.width > 1500 ? 1 : 0);
    expect([await sideways(), await down()]).toEqual([0, 0]);
    await page.keyboard.press("o");
    expect(await sideways()).toBe(0);
    await page.keyboard.press("f");
    await expect(page.locator(".say")).toBeVisible();
    expect(await sideways()).toBe(0);
    for (const slot of ["pool", "words", "co", "place", "found", "pay", "more", "order"]) {
      await page.locator(`[data-slot=${slot}]`).click();
      expect(await sideways(), slot).toBe(0);
    }
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "See all", exact: true }).click();
    expect(await sideways()).toBe(0);
    for (const [name, link] of [["Applied", "Applied"], ["Filtered out", null], ["Runs", null], ["Needs you", null]] as const) {
      if (link === null) await viaMore(page, name);
      else await page.getByRole("link", { name: link, exact: true }).click();
      await expect(page).toHaveTitle(`${name} · boardwatch`);
      await page.waitForTimeout(300);
      expect(await sideways(), name).toBe(0);
    }
  });
}

test("the page follows the system's theme until one is chosen, and a choice survives a reload", async ({ page, viewer }) => {
  const isDark = () =>
    page.evaluate(() => {
      const canvas = document.createElement("canvas").getContext("2d");
      if (canvas === null) throw new Error("no canvas");
      canvas.fillStyle = getComputedStyle(document.documentElement).backgroundColor;
      canvas.fillRect(0, 0, 1, 1);
      const [r = 0, g = 0, b = 0] = canvas.getImageData(0, 0, 1, 1).data;
      return r + g + b < 200;
    });
  await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
  await openJobs(page, viewer);
  await expect.poll(isDark).toBe(false);
  await page.emulateMedia({ colorScheme: "dark" });
  await expect.poll(isDark).toBe(true);
  await page.getByRole("button", { name: "View" }).click();
  const light = page.getByRole("switch", { name: "Light" });
  await expect(light).toHaveAttribute("aria-checked", "false");
  // The switch follows too, with the menu open.
  await page.emulateMedia({ colorScheme: "light" });
  await expect(light).toHaveAttribute("aria-checked", "true");
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(light).toHaveAttribute("aria-checked", "false");
  await light.click();
  await expect(light).toHaveAttribute("aria-checked", "true");
  await expect.poll(isDark).toBe(false);
  await page.reload();
  await expect(title(page)).toBeVisible();
  await expect.poll(isDark).toBe(false);
});

test("the font is the page's own, and every company brings its own colour", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  expect(await page.evaluate(async () => (await document.fonts.ready, document.fonts.check('750 40px "Schibsted Grotesk"')))).toBe(true);
  const hue = () => page.evaluate(() => document.documentElement.style.getPropertyValue("--h"));
  const first = await hue();
  await page.keyboard.press("j");
  await expect.poll(hue).not.toBe(first);
  await page.keyboard.press("f");
  await expect.poll(hue).toBe("250");
});

test("with reduced motion nothing slides or fades", async ({ page, viewer }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await openJobs(page, viewer);
  await page.keyboard.press("j");
  const long = await page.evaluate(() => document.getAnimations().filter((a) => Number(a.effect?.getTiming().duration ?? 0) > 100).length);
  expect(long).toBe(0);
  await expect(title(page)).toHaveText("Platform Engineer");
});

test("a menu opens and closes by keyboard, and its keys decide nothing", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  const view = page.getByRole("button", { name: "View" });
  await view.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("switch", { name: "Up next" })).toBeVisible();
  await page.keyboard.press("s");
  await page.keyboard.press("a");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("switch", { name: "Up next" })).toBeHidden();
  await expect(view).toBeFocused();
  await expect(left(page)).toHaveText("5 left");
  expect(await queued(page, viewer)).toEqual(APPLY);
});

test("the token leaves the address bar and survives a reload; a wrong one says so and shows no job", async ({ page, viewer }) => {
  await openJobs(page, viewer);
  expect(page.url()).not.toContain(viewer.token);
  await page.reload();
  await expect(title(page)).toHaveText(APPLY[0] ?? "");
  await page.evaluate(() => { window.localStorage.clear(); });
  await page.goto(`${viewer.origin}/#wrong-token-value`);
  await page.reload();
  const alert = page.getByRole("alert");
  await expect(alert).toContainText("The jobs could not be loaded.");
  await expect(alert).toContainText("Not authorised.");
  expect(page.url()).not.toContain("wrong-token-value");
  await expect(page.getByText(APPLY[0] ?? "")).toHaveCount(0);
});
