import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../api/types";
import { TOKEN_EVENT } from "../api/token";
import { serveJobs, type JobsServer } from "../test/jobsServer";
import { appliedResponse, queueRow } from "../test/rows";

/*
 * The promise the Jobs screen makes: what comes up is every undecided job the session asks for, and
 * nothing else, whatever the reader did to get there. Each named test is a way it was once broken.
 *
 * `wanted` below is the judge. It is written from the rules in words, over the server's own rows, and
 * imports nothing from the code it judges.
 */
vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(), getApplied: vi.fn(), getDetail: vi.fn(), getAnswers: vi.fn(),
  getRuns: vi.fn(() => Promise.reject(new Error("not needed"))),
  getCompanions: vi.fn(() => Promise.reject(new Error("not needed"))),
  getVersion: vi.fn(() => Promise.reject(new Error("not needed"))),
  markApplied: vi.fn(), markSkipped: vi.fn(), unskip: vi.fn(), unapply: vi.fn(), report: vi.fn(), unreport: vi.fn(),
  setFollowUp: vi.fn(), clearFollowUp: vi.fn(), skipMany: vi.fn(), unskipMany: vi.fn(), manualMany: vi.fn(),
  unmanualMany: vi.fn(), markNotSenior: vi.fn(), unmarkNotSenior: vi.fn(), revealFolder: vi.fn(), openPdf: vi.fn(),
}));

import * as client from "../api/client";
import { App } from "../App";

const NOW = new Date("2026-12-21T15:00:00");
const DAY = 86_400_000;
const daysAgo = (days: number): string => new Date(NOW.getTime() - days * DAY).toISOString();

type Held = { site: Record<string, number>; place: Record<string, number>; co: Record<string, number>; spon: number; found: number; pay: number; loose: boolean; words: string };
const held = (): Held => {
  const raw = JSON.parse(localStorage.getItem("boardwatch.jobs.session") ?? "{}") as Partial<Held>;
  return { site: {}, place: {}, co: {}, spon: 0, found: 0, pay: 0, loose: false, words: "", ...raw };
};

const SITE_OF: [string, string][] = [["myworkdayjobs.com", "Workday"], ["oraclecloud.com", "Oracle"], ["linkedin.com", "LinkedIn"], ["ycombinator.com", "Y Combinator"]];
const siteOf = (row: QueueRow): string => SITE_OF.find(([host]) => (row.apply_url ?? "").includes(host))?.[1] ?? "Company's own site";
/** Every row of this file names its state in full, or is remote, or says nothing readable. */
const stateOf = (row: QueueRow): string => {
  const text = row.locations.join();
  return ["Texas", "California", "Remote"].find((state) => text.includes(state)) ?? "Place not clear";
};
const kindOf = (row: QueueRow): string => [row.company, row.title, ...row.locations].join("|");

function fitsHeld(row: QueueRow, s: Held): boolean {
  const asked = (marks: Record<string, number>, has: (key: string) => boolean): boolean => {
    const yes = Object.keys(marks).filter((key) => marks[key] === 1);
    const no = Object.keys(marks).filter((key) => marks[key] === -1);
    return !no.some(has) && (yes.length === 0 || yes.some(has));
  };
  const age = row.posted_days ?? Math.round((NOW.getTime() - Date.parse(row.first_seen)) / DAY);
  const top = row.pay == null ? null : row.pay.period === "hour" ? row.pay.high * 2080 : row.pay.high;
  return (
    asked(s.site, (key) => siteOf(row) === key) &&
    asked(s.place, (key) => stateOf(row) === key) &&
    asked(s.co, (key) => (key === "#yc" ? siteOf(row) === "Y Combinator" : key === "#staff" ? row.staffing === true : row.company === key)) &&
    (row.sponsor_seen?.computing_rows ?? 0) >= s.spon &&
    (s.found === 0 || age <= s.found) &&
    (s.pay === 0 || (top === null ? s.loose : top >= s.pay * 1000)) &&
    (s.words === "" || row.title.toLowerCase().includes(s.words.toLowerCase()))
  );
}

/** The kinds of job the session must hold: fitting, undecided, and no repost of a decided one. */
function wanted(server: JobsServer): string[] {
  const all = [...server.lanes.rows, ...server.lanes.manual];
  const done = new Set(all.filter((row) => server.decided.has(row.posting_id)).map(kindOf));
  const s = held();
  return [...new Set(all.filter((row) => !server.decided.has(row.posting_id) && !done.has(kindOf(row)) && fitsHeld(row, s)).map(kindOf))].sort();
}

async function pass(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}
const key = (name: string): void => {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: name });
};
const press = async (name: string): Promise<void> => {
  key(name);
  await pass(700); // past the decision lock
};
const inOneJob = (): boolean => screen.queryByRole("button", { name: "Later" }) !== null || screen.queryByText("That’s everything in this session.") !== null;
const title = (): string | null => screen.getByRole("heading", { level: 1 }).textContent;
const left = (): number => Number(document.querySelector("[data-left]")?.textContent.replace(/\D/g, "") ?? "NaN");

/** The whole queue as the screen holds it, read from "See all" and back. */
function queueOnScreen(byId: Map<number, QueueRow>): QueueRow[] {
  const all = screen.queryByRole("button", { name: "See all" });
  if (all === null) return [];
  fireEvent.click(all);
  const ids = [...document.querySelectorAll<HTMLElement>(".every [data-job]")].map((row) => Number(row.dataset["job"]));
  fireEvent.click(screen.getByRole("button", { name: "One at a time" }));
  return ids.map((id) => byId.get(id) as QueueRow);
}

async function openOn(rows: QueueRow[], review: QueueRow[] = []) {
  const server = serveJobs(client, { rows, review });
  render(<App />);
  await pass(50);
  return { server, byId: new Map([...rows, ...review].map((row) => [row.posting_id, row])) };
}
const filters = async () => {
  await press("f");
};
const slot = (name: string): void => {
  fireEvent.click(document.querySelector(`[data-slot=${name}]`) as HTMLElement);
};
const choose = (name: string): void => {
  fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${name}[\\d,]*$`) }));
};

const workday = "https://acme.wd1.myworkdayjobs.com/x/1";
const oracle = "https://acme.oraclecloud.com/1";

beforeEach(() => {
  vi.useFakeTimers({ now: NOW });
  window.location.hash = "#/queue";
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  window.location.hash = "";
});

describe("the session is what comes up", () => {
  it("new is the posting date, and the day we found it only when there is none", async () => {
    const { byId } = await openOn([
      queueRow({ title: "Posted long ago, found today", posted_days: 30, first_seen: daysAgo(0) }),
      queueRow({ title: "Posted this week", posted_days: 7, first_seen: daysAgo(7) }),
      queueRow({ title: "No date, found this week", posted_days: null, first_seen: daysAgo(5) }),
      queueRow({ title: "No date, found long ago", posted_days: null, first_seen: daysAgo(20) }),
    ]);
    await filters();
    fireEvent.click(screen.getByRole("button", { name: "Last week" }));
    await press("Escape");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["Posted this week", "No date, found this week"]);
  });

  it("the same title in another place is its own job, and a repeat is the first after sorting", async () => {
    const same = { company: "Tetra", title: "Engineer" };
    const { byId } = await openOn([
      queueRow({ ...same, posting_id: 901, locations: ["Austin, Texas"], posted_days: 9 }),
      queueRow({ ...same, posting_id: 902, locations: ["Austin, TX, United States"], posted_days: 1 }),
      queueRow({ ...same, posting_id: 903, locations: ["Dallas, Texas"], posted_days: 5 }),
    ]);
    expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([901, 903]);
    await filters();
    fireEvent.click(screen.getByRole("button", { name: "Newest first" }));
    await press("Escape");
    expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([902, 903]);
  });

  it("a repost of a decided job stays away, after a reload too, and comes back with Undo", async () => {
    const same = { company: "Tetra", title: "Engineer", locations: ["Austin, Texas"] };
    const rows = [queueRow({ ...same, posting_id: 911 }), queueRow({ ...same, posting_id: 912 }), queueRow({ title: "Other" })];
    const { byId } = await openOn(rows);
    await press("s");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["Other"]);
    await press("z");
    expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([911, rows[2]?.posting_id]);
    await press("s");
    document.body.replaceChildren();
    render(<App />, { container: document.body.appendChild(document.createElement("div")) });
    await pass(50);
    expect(left()).toBe(1);
  });

  it("jumping to a job loses none of those passed", async () => {
    const rows = ["A", "B", "C", "D", "E"].map((name) => queueRow({ title: `${name} job` }));
    const { server, byId } = await openOn(rows);
    window.innerWidth = 2560;
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });
    fireEvent.click(within(screen.getByRole("complementary", { name: "Up next" })).getByRole("button", { name: /D job/ }));
    await pass(700);
    expect(title()).toBe("D job");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["D job", "A job", "B job", "C job", "E job"]);
    for (let i = 0; i < 5; i += 1) await press("s");
    expect(server.decided.size).toBe(5);
    window.innerWidth = 1024;
  });

  it.each(["Escape", "f", "/", "Jobs link", "Start"])("leaving the filters by %s applies them", async (way) => {
    const { byId } = await openOn([
      queueRow({ title: "On Workday", apply_url: workday }),
      queueRow({ title: "On Oracle", apply_url: oracle }),
    ]);
    await filters();
    choose("Oracle");
    if (way === "Jobs link") {
      // Leaves the page for another and comes back.
      fireEvent.click(screen.getByRole("link", { name: "Jobs" }));
      if (!inOneJob()) await press("Escape");
    } else if (way === "Start") fireEvent.click(screen.getByRole("button", { name: "Start with 1 job" }));
    else await press(way);
    await pass(700);
    expect(title()).toBe("On Oracle");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["On Oracle"]);
  });

  it("Undo puts no job in a session it does not fit, and says where the job went", async () => {
    const { byId, server } = await openOn([
      queueRow({ title: "On Workday", apply_url: workday }),
      queueRow({ title: "On Oracle", apply_url: oracle }),
    ]);
    await press("s");
    await filters();
    choose("Oracle");
    await press("Escape");
    await press("z");
    expect(server.decided.size).toBe(0);
    expect(title()).toBe("On Oracle");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["On Oracle"]);
    expect(screen.getByText("Undone. On Workday is back in your jobs, outside this session")).toBeTruthy();
  });

  it("Undo takes back the last decision made, whichever answer comes first", async () => {
    const { server, byId } = await openOn(["A", "B", "C", "D"].map((name) => queueRow({ title: `${name} job` })));
    const undecided = () => queueOnScreen(byId).map((row) => row.title);
    await press("s"); // A, saved
    server.wait = (call) => (call === "write" ? 3_000 : 0);
    await press("s"); // B, still on its way
    await press("z");
    expect(screen.getByText("Still saving the last change. It will be undone as soon as it is saved")).toBeTruthy();
    await pass(8_000);
    // The press counted: B is back with no second one, and A stays decided.
    expect(undecided()).toEqual(["B job", "C job", "D job"]);

    server.wait = (call) => (call === "write" ? 3_000 : 0);
    await press("s"); // B, answered last
    server.wait = () => 0;
    await press("s"); // C, answered first
    await pass(5_000);
    await press("z");
    expect(undecided()).toEqual(["C job", "D job"]);
  });

  /** A skipped and saved, then B skipped with its answer held back. */
  async function skipWithBHeld() {
    const opened = await openOn(["A", "B", "C", "D"].map((name) => queueRow({ title: `${name} job` })));
    await press("s");
    opened.server.wait = (call) => (call === "write" ? 3_000 : 0);
    return {
      ...opened,
      undecided: () => queueOnScreen(opened.byId).map((row) => row.title),
      unskips: () => opened.server.writes.filter((write) => write.startsWith("unskip")),
      id: (title: string) => [...opened.byId.values()].find((row) => row.title === title)?.posting_id ?? 0,
    };
  }

  it("z while the change is being saved undoes it once saved, and never the one before", async () => {
    const { server, undecided, unskips, id } = await skipWithBHeld();
    await press("s");
    await press("z");
    await press("z");
    await pass(8_000);
    expect(unskips()).toEqual([`unskip ${String(id("B job"))}`]);
    expect([...server.decided.keys()]).toEqual([id("A job")]);
    expect(undecided()).toEqual(["B job", "C job", "D job"]);
  });

  it("z on a change that is then refused sends no undo", async () => {
    const { server, undecided, unskips } = await skipWithBHeld();
    server.refuse = () => true;
    await press("s");
    await press("z");
    await pass(8_000);
    expect(undecided()).toEqual(["B job", "C job", "D job"]);
    expect(unskips()).toEqual([]);
    expect(screen.getByText(/The store is busy/)).toBeTruthy();
  });

  it("z on a change still being saved undoes that one, after another was started too", async () => {
    const { server, undecided, id } = await skipWithBHeld();
    await press("s"); // B, held back
    await press("z");
    server.wait = () => 0;
    await press("s"); // C, answered first
    await pass(8_000);
    expect([...server.decided.keys()]).toEqual([id("A job"), id("C job")]);
    expect(undecided()).toEqual(["B job", "D job"]);
    await press("z");
    expect(undecided()).toEqual(["B job", "C job", "D job"]);
  });

  it("z on a change still being saved leaves the reader on the page they went to meanwhile", async () => {
    const { server, id } = await skipWithBHeld();
    await press("s");
    await press("z");
    act(() => {
      window.location.hash = "#/applied";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    await pass(8_000);
    expect([...server.decided.keys()]).toEqual([id("A job")]);
    expect(window.location.hash).toBe("#/applied");
    expect(screen.getByText("Undone. B job is back in your jobs")).toBeTruthy();
  });

  it("Undo after Later brings that job back, and leaves the skip before it", async () => {
    const { server, byId } = await openOn(["A", "B", "C"].map((name) => queueRow({ title: `${name} job` })));
    await press("s");
    await press("l");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["C job", "B job"]);
    await press("z");
    expect(title()).toBe("B job");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["B job", "C job"]);
    expect(server.decided.size).toBe(1);
  });

  it.each(["One at a time", "Escape", "f"])("filters left through the full list, then %s, are applied too", async (way) => {
    await openOn([
      queueRow({ title: "On Workday", apply_url: workday }),
      ...Array.from({ length: 40 }, (_, i) => queueRow({ title: `On Oracle ${String(i)}`, apply_url: oracle })),
    ]);
    await filters();
    choose("Oracle");
    fireEvent.click(screen.getByRole("button", { name: "See all 40" }));
    await pass(700);
    if (way === "One at a time") fireEvent.click(screen.getByRole("button", { name: way }));
    else await press(way);
    if (way === "f") await press("Escape");
    await pass(700);
    expect(title()).toBe("On Oracle 0");
    expect(screen.queryByText(/outside your session/)).toBeNull();
  });

  describe("with repeats shown, then folded", () => {
    const same = { company: "Tetra", title: "Engineer", locations: ["Austin, Texas"] };
    const pay = (high: number) => ({ low: 50_000, high, period: "year", sign: "$" });
    const shown = () => Number(new URLSearchParams(window.location.hash.split("?")[1]).get("lead"));
    beforeEach(() => {
      localStorage.setItem("boardwatch.jobs.session", JSON.stringify({ repeats: false }));
    });
    const fold = () => {
      slot("more");
      fireEvent.click(screen.getByRole("switch", { name: /repeat/i }));
    };

    it("Undo does not bring up the copy the session folds away", async () => {
      const { byId } = await openOn([
        queueRow({ ...same, posting_id: 921, pay: pay(90_000) }),
        queueRow({ ...same, posting_id: 922, pay: pay(150_000) }),
      ]);
      await press("s");
      await filters();
      fold();
      slot("order");
      fireEvent.click(screen.getByRole("button", { name: "Highest pay first" }));
      await press("Escape");
      await press("z");
      expect(shown()).toBe(922);
      expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([922]);
    });

    it("Undo of one copy leaves the other copy decided", async () => {
      const { byId } = await openOn([
        queueRow({ ...same, posting_id: 931 }),
        queueRow({ ...same, posting_id: 932 }),
        queueRow({ posting_id: 933, title: "Other" }),
      ]);
      await press("s");
      await press("s");
      await press("z");
      await filters();
      fold();
      await press("Escape");
      expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([933]);
    });
  });

  it("counts aloud the jobs a filter cannot read, and the offer adds exactly that many", async () => {
    const pay = (high: number) => ({ low: 50_000, high, period: "year", sign: "$" });
    await openOn([
      queueRow({ title: "Pays", pay: { low: 55, high: 75, period: "hour", sign: "$" }, locations: ["Austin, Texas"] }), // 156,000 a year
      queueRow({ title: "Pays less", pay: pay(90_000), locations: ["Austin, Texas"] }),
      queueRow({ title: "Says nothing", pay: null, locations: ["Austin, Texas"] }),
      queueRow({ title: "Says nothing either", pay: null, locations: ["Main campus"], remote_policy: null }),
    ]);
    await filters();
    slot("pay");
    choose("\\$120k or more");
    expect(screen.getByRole("button", { name: "Start with 1 job" })).toBeTruthy();
    const line = document.querySelector("[data-blind=pay]") as HTMLElement;
    expect(line.textContent).toContain("2 jobs left out because we found no pay range in them.");
    fireEvent.click(within(line).getByRole("button"));
    expect(screen.getByRole("button", { name: "Start with 3 jobs" })).toBeTruthy();
    slot("place");
    choose("Texas");
    expect(document.querySelector("[data-blind=place]")?.textContent).toContain("1 job left out because we could not read where it is.");
  });

  it("not always wins, over a choice of the same part too", async () => {
    const { byId } = await openOn([
      queueRow({ title: "Texas only", locations: ["Austin, Texas"], remote_policy: null }),
      queueRow({ title: "Texas or remote", locations: ["Austin, Texas", "Remote"], remote_policy: null }),
      queueRow({ title: "California", locations: ["San Jose, California"], remote_policy: null }),
    ]);
    await filters();
    slot("place");
    choose("Texas");
    fireEvent.click(screen.getByRole("button", { name: "Not Remote" }));
    await press("Escape");
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["Texas only"]);
  });

  it("an answer that comes while a decision is being saved never brings the job back", async () => {
    const { server } = await openOn(["A", "B", "C"].map((name) => queueRow({ title: `${name} job` })));
    server.lanes.rows.push(queueRow({ title: "New job" }));
    await pass(30_000);
    server.wait = (call) => (call === "read" ? 100 : 5_000);
    key("s");
    await pass(100);
    fireEvent.click(screen.getByRole("button", { name: "Add 1 new" })); // answered long before the skip is saved
    await pass(1_000);
    expect(left()).toBe(2);
    await pass(8_000);
    expect(left()).toBe(3);
    expect(server.decided.size).toBe(1);
  });

  it("Undo brings a job back even when the list was read again since", async () => {
    const { server, byId } = await openOn(["A", "B"].map((name) => queueRow({ title: `${name} job` })));
    await press("s");
    server.lanes.rows.push(queueRow({ title: "New job" }));
    byId.set(server.lanes.rows[2]?.posting_id ?? 0, server.lanes.rows[2] as QueueRow);
    await pass(30_000);
    fireEvent.click(screen.getByRole("button", { name: "Add 1 new" }));
    await pass(700);
    expect(left()).toBe(2);
    await press("z");
    await pass(700);
    expect(queueOnScreen(byId).map((row) => row.title)).toEqual(["A job", "B job", "New job"]);
  });

  it("an answer asked for before a decision never brings the job back", async () => {
    const { server } = await openOn(["A", "B", "C"].map((name) => queueRow({ title: `${name} job` })));
    server.lanes.rows.push(queueRow({ title: "New job" }));
    await pass(30_000);
    server.wait = (call) => (call === "read" ? 3_000 : 10);
    fireEvent.click(screen.getByRole("button", { name: "Add 1 new" })); // asked now, answered in 3 s
    await press("s");
    await pass(8_000);
    expect(left()).toBe(3);
    expect(title()).toBe("B job");
  });

  it("nor does the answer a new credential asked for before it", async () => {
    const { server } = await openOn(["A", "B", "C"].map((name) => queueRow({ title: `${name} job` })));
    server.wait = (call) => (call === "read" ? 3_000 : 10);
    window.dispatchEvent(new Event(TOKEN_EVENT)); // asked now, answered in 3 s
    await press("s");
    await pass(8_000);
    expect(left()).toBe(2);
    expect(title()).toBe("B job");
  });

  it("time alone moves no job and swaps no copy, and a job too old for the session leaves it", async () => {
    // Read at 15:00 on the 21st. The older copy turns 2 days old at 16:00, the newer one at 20:00.
    const at = (text: string, days: number) => ({ posted_days: days, posted_at: new Date(text).toISOString() });
    const copies = [
      queueRow({ company: "Acme", title: "Engineer", locations: ["Austin, Texas"], ...at("2026-12-19T16:00:00", 1) }),
      queueRow({ company: "Acme", title: "Engineer", locations: ["Austin, Texas"], ...at("2026-12-19T20:00:00", 1) }),
    ];
    const other = queueRow({ company: "Bolt", title: "Designer", ...at("2026-12-19T21:00:00", 1) });
    const { byId } = await openOn([...copies, other]);
    await filters();
    fireEvent.click(screen.getAllByRole("button", { name: /^Newest first/ })[0] as HTMLElement);
    await press("Escape");
    const before = queueOnScreen(byId).map((row) => row.posting_id);
    expect(before).toEqual([copies[0]?.posting_id, other.posting_id]);
    await pass(2 * 3_600_000); // 17:00
    expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual(before);
    await filters();
    slot("found");
    fireEvent.click(screen.getByRole("button", { name: /^Since yesterday/ }));
    await press("Escape");
    expect(queueOnScreen(byId).map((row) => row.posting_id)).toEqual([copies[1]?.posting_id, other.posting_id]);
    await pass(4 * 3_600_000); // 21:00
    expect(queueOnScreen(byId)).toEqual([]);
  });

  it("a tab left open counts the days as the server does, and a job is never younger after a reload", async () => {
    // Posted at 9:00 on the 18th, and it is 15:00 on the 21st: the third period of 24 hours is over.
    await openOn([
      queueRow({ title: "Posted", posted_days: 3, posted_at: new Date("2026-12-18T09:00:00").toISOString(), first_seen: daysAgo(3) }),
      queueRow({ title: "Found", posted_days: null, first_seen: daysAgo(0) }),
    ]);
    const said = () => document.body.textContent;
    expect(said()).toContain("Posted 3 days ago");
    await pass(10 * 3_600_000); // 1:00 on the 22nd: another date, not yet another 24 hours
    expect(said()).toContain("Posted 3 days ago");
    await pass(9 * 3_600_000); // 10:00 on the 22nd
    expect(said()).toContain("Posted 4 days ago");
    await pass(DAY);
    await press("j");
    expect(said()).toContain("Found 2 days ago");
  });
});

/** A fixed sequence, so a failure can be walked again. */
function dice(seed: number): (sides: number) => number {
  let at = seed;
  return (sides) => {
    at = (at * 1_103_515_245 + 12_345) & 0x7fffffff;
    return (at >> 8) % sides;
  };
}

describe("a random walk", () => {
  it.each([7, 41])("the queue is always exactly the session (seed %i)", async (seed) => {
    const roll = dice(seed);
    const from = <T,>(list: readonly T[]): T => list[roll(list.length)] as T;
    const urls = [workday, oracle, "https://www.linkedin.com/jobs/1", "https://www.ycombinator.com/1", "https://acme.example/jobs"];
    const rows = Array.from({ length: 46 }, (_, i) =>
      queueRow({
        // Few names, so that repeats and reposts are common.
        company: from(["Acme", "Bolt", "Cord", "Dune"]),
        title: from(["Backend Engineer", "iOS Engineer", "Data Engineer"]),
        locations: [from(["Austin, Texas", "Dallas, Texas", "San Jose, California", "Remote", "Main campus"])],
        remote_policy: null,
        apply_url: from(urls),
        posted_days: from([0, 1, 5, 20, null]),
        first_seen: daysAgo(from([0, 2, 6, 30])),
        pay: from([null, { low: 50_000, high: 90_000, period: "year", sign: "$" }, { low: 60, high: 80, period: "hour", sign: "$" }]),
        sponsor_seen: from([null, { computing_rows: 5, computing_low_wage_rows: 0, latest_decision: null }, { computing_rows: 400, computing_low_wage_rows: 0, latest_decision: null }]),
        staffing: from([null, false, true]),
        score: i,
      }),
    );
    const { server, byId } = await openOn(rows);
    server.wait = (call) => (call === "read" ? roll(4) * 400 : roll(3) * 200);
    server.refuse = () => roll(12) === 0;

    let checked = 0;
    let decisions = 0;
    for (let step = 0; step < 260; step += 1) {
      if (inOneJob()) {
        const what = from(["s", "s", "a", "l", "j", "k", "z", "z", "f", "new"]);
        if (what === "new") {
          const add = screen.queryByRole("button", { name: /^Add \d+ new$/ });
          if (add !== null) fireEvent.click(add);
        } else key(what);
        if (what === "s" || what === "a") decisions += 1;
      } else {
        const what = roll(5);
        const plan = document.querySelector(".plan") as HTMLElement;
        const options = [...plan.querySelectorAll<HTMLElement>(".panel .opt button")];
        const quick = [...plan.querySelectorAll<HTMLElement>(".saved button")];
        if (what === 0) key("Escape");
        else if (what === 1) fireEvent.click(plan.querySelector("[data-start]") as HTMLElement);
        else if (what === 2) slot(from(["site", "place", "spon", "found", "pay", "co"]));
        else if (what === 3) fireEvent.click(from(quick));
        else if (options.length > 0) fireEvent.click(from(options));
      }
      await pass(from([50, 700, 700, 2_500]));
      if (!inOneJob()) continue;
      // Whatever is still on its way has to land before the server and the screen can be compared.
      await pass(2_500);
      checked += 1;
      const shown = queueOnScreen(byId);
      const at = `seed ${String(seed)}, step ${String(step)}, session ${JSON.stringify(held())}`;
      expect(shown.map(kindOf).sort(), at).toEqual(wanted(server));
      expect(left() || 0, at).toBe(shown.length);
      expect(shown.length === 0 || shown.some((row) => row.title === title()), at).toBe(true);
    }
    expect(checked).toBeGreaterThan(90);
    expect(decisions).toBeGreaterThan(20);
    // A walk takes about 20 s on an ordinary CI runner; the limit is only there to end a hang.
  }, 240_000);
});
