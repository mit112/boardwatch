import { describe, expect, it } from "vitest";

import type { QueueRow } from "../api/types";
import { placeKey, placesOf } from "../lib/places";
import {
  EMPTY,
  TYPED,
  after,
  blindSpots,
  jumpTo,
  jobsOf,
  pick,
  readSession,
  shortName,
  tally,
  wordsFor,
  type Ask,
  type Job,
  type Session,
} from "../lib/session";
import { theWork } from "../lib/theWork";
import { queueResponse, queueRow } from "../test/rows";

/* The parts of a session on their own. What the screen makes of them is `jobsTrust.test.tsx`. */

const NOW = new Date("2026-12-21T15:00:00");
const jobs = (rows: QueueRow[], review: QueueRow[] = []): Job[] => jobsOf(queueResponse(rows, review), NOW);
const ask = (rows: QueueRow[], session: Partial<Session> = {}): Ask => ({ jobs: jobs(rows), session: { ...EMPTY, ...session }, decided: new Map() });
const titles = (found: Job[]): string[] => found.map((job) => job.row.title);

describe("where a job is", () => {
  it.each([
    [["Austin, TX"], ["Texas"]],
    [["San Jose, California, United States"], ["California"]],
    [["US, CA, Santa Clara"], ["California"]],
    [["Cambridge, MA 02139"], ["Massachusetts"]],
    [["Washington, DC"], ["District of Columbia"]],
    [["Seattle, Washington"], ["Washington"]],
    [["Charleston, West Virginia"], ["West Virginia"]],
    [["San Juan, Puerto Rico"], ["Puerto Rico"]],
    [["New York City, New York", "Remote, US"], ["New York", "Remote"]],
    [["Dallas-Fort Worth"], ["Place not clear"]],
    [["In the office"], ["Place not clear"]], // "in" is not Indiana
    [[], ["Place not clear"]],
  ])("reads %j as %j", (locations, expected) => {
    expect(placesOf({ locations, location: null, remote_policy: null })).toEqual(expected);
  });

  it("names the same place one way, and another city of the state another way", () => {
    const key = (...locations: string[]) => placeKey({ locations, location: null, remote_policy: null });
    expect(key("Austin, TX")).toBe(key("Austin, Texas, United States"));
    expect(key("Austin, TX", "Dallas, TX")).toBe(key("Dallas, Texas", "Austin, Texas"));
    expect(key("Austin, TX")).not.toBe(key("Dallas, TX"));
    expect(key("San Francisco")).toBe(key("San Francisco, CA"));
    expect(key("San Francisco, United States")).toBe(key("San Francisco, California"));
    expect(key("San Francisco")).not.toBe(key("Palo Alto"));
    expect(key("San Jose, Costa Rica")).not.toBe(key("San Jose, CA"));
    expect(key("Charleston, West Virginia")).not.toBe(key("Charleston, Virginia"));
  });
});

describe("what a session asks for", () => {
  it("takes words from the title, with a minus for a word to leave out", () => {
    const rows = ["Backend Engineer", "Backend Engineer, Java", "iOS Engineer"].map((title) => queueRow({ title }));
    expect(titles(pick(ask(rows, { words: "backend, -java" })))).toEqual(["Backend Engineer"]);
    expect(titles(pick(ask(rows, { words: "ios, java" })))).toEqual(["Backend Engineer, Java", "iOS Engineer"]);
    expect(pick(ask(rows, { words: " , - " }))).toHaveLength(3);
  });

  it("'every requirement met' takes no job that names none, or that nothing has read", () => {
    const rows = [
      queueRow({ title: "Met", checks: { met: 2, open: 0 } }),
      queueRow({ title: "One open", checks: { met: 2, open: 1 } }),
      queueRow({ title: "None named", checks: { met: 0, open: 0 } }),
      queueRow({ title: "Not read", checks: null }),
    ];
    const asked = ask(rows, { clean: true });
    expect(titles(pick(asked))).toEqual(["Met"]);
    expect(blindSpots(asked).map((spot) => spot.count)).toEqual([2]);
  });

  it("two rules at once still count every job one could not read and the other did not refuse", () => {
    const rows = [
      queueRow({ title: "Both", checks: { met: 2, open: 0 }, coverage: 0.9 }),
      queueRow({ title: "Skills not read", checks: { met: 2, open: 0 }, coverage: null }),
      queueRow({ title: "Needs not read", checks: null, coverage: 0.9 }),
      queueRow({ title: "Nothing read", checks: null, coverage: null }),
      queueRow({ title: "Open need, skills not read", checks: { met: 1, open: 1 }, coverage: null }),
      queueRow({ title: "Few skills, needs not read", checks: null, coverage: 0.1 }),
    ];
    const asked = ask(rows, { clean: true, match: 50 });
    expect(titles(pick(asked))).toEqual(["Both"]);
    expect(blindSpots(asked).map((spot) => [spot.count, spot.because[0]])).toEqual([
      [2, "we could not read a requirement in it"],
      [1, "it names no skill we know"],
    ]);
  });

  it("finds a typed city, whatever the state list could read", () => {
    const rows = [queueRow({ title: "In", locations: ["Greater Oslo area"] }), queueRow({ title: "Out", locations: ["Austin, TX"] })];
    expect(titles(pick(ask(rows, { place: { [`${TYPED}oslo`]: 1 } })))).toEqual(["In"]);
  });

  it("keeps senior roles and jobs set aside out of the jobs to apply to", () => {
    const all = jobs([queueRow({ title: "Mine" })], [
      queueRow({ title: "Senior", review_reason: "seniority_above_band" }),
      queueRow({ title: "Held", review_reason: "unevaluated" }),
      queueRow({ title: "Held, no reason", review_reason: null }),
    ]);
    const of = (pool: Session["pool"]) => titles(pick({ jobs: all, session: { ...EMPTY, pool }, decided: new Map() }));
    expect([of("jobs"), of("senior"), of("aside")]).toEqual([["Mine"], ["Senior"], ["Held", "Held, no reason"]]);
  });

  it("every count beside a choice is the count that choice gives", () => {
    const some = <T,>(list: readonly T[], i: number): T => list[i % list.length] as T;
    const rows = Array.from({ length: 60 }, (_, i) =>
      queueRow({
        company: some(["Acme", "Bolt", "Cord"], i * 7),
        title: some(["Engineer", "Developer"], i * 3),
        locations: some([["Austin, TX"], ["Austin, Texas", "Remote"], ["Oslo"], ["Dallas, TX"]], i * 5),
        remote_policy: null,
        apply_url: some(["https://a.myworkdayjobs.com/1", "https://www.linkedin.com/1", "https://acme.example"], i * 11),
      }),
    );
    for (const repeats of [true, false]) {
      const asked = ask(rows, { repeats, words: "e" });
      const first = asked.jobs[0] as Job;
      const held = { ...asked, decided: new Map([[first.kind, [first.id]]]) };
      const parts = { site: (job: Job) => [job.site], place: (job: Job) => job.places, co: (job: Job) => [job.row.company] };
      for (const [part, read] of Object.entries(parts) as ["site" | "place" | "co", (job: Job) => string[]][]) {
        const counts = tally(held, part, read);
        expect(counts.size).toBeGreaterThan(1);
        for (const [key, count] of counts) {
          expect(pick({ ...held, session: { ...held.session, [part]: { [key]: 1 } } }).length, `${part} ${key}`).toBe(count);
        }
      }
    }
  });

  it("puts a job with no date, pay or filings last, never first", () => {
    const pay = { low: 1, high: 100_000, period: "year", sign: "$" };
    const rows = [
      queueRow({ title: "Bare", posted_days: null, first_seen: "" }),
      queueRow({ title: "Full", posted_days: 3, pay, sponsor_seen: { computing_rows: 4, computing_low_wage_rows: 0, latest_decision: null } }),
    ];
    for (const order of ["new", "pay", "spon"] as const) expect(titles(pick(ask(rows, { order })))).toEqual(["Full", "Bare"]);
  });
});

describe("in words", () => {
  it("says a session the way it is read", () => {
    const s: Session = { ...EMPTY, site: { Workday: 1, Oracle: 1 }, co: { "#staff": -1 }, spon: 100, pay: 120, loose: true, order: "new" };
    expect(wordsFor("site", s)).toBe("Workday or Oracle");
    expect(wordsFor("co", s)).toBe("any company except staffing and consulting firms");
    expect(shortName(s)).toBe(
      "Workday or Oracle · any company except staffing and consulting firms · big visa sponsors · $120k or more or not listed · newest first",
    );
    expect(shortName(EMPTY)).toBe("All jobs");
    expect(shortName({ ...EMPTY, repeats: false })).toBe("repeats shown");
  });
});

describe("what storage may hold", () => {
  it.each([null, 4, "x", [], { pool: "toString", site: "Workday", spon: "9", order: {}, place: { Texas: 5 } }])("%j reads as a session that asks for nothing", (raw) => {
    expect(readSession(raw)).toEqual(EMPTY);
  });
  it("a kept session comes back whole", () => {
    const s: Session = { ...EMPTY, pool: "aside", why: { unevaluated: -1 }, place: { Texas: 1 }, words: "ios", repeats: false, match: 75 };
    expect(readSession(JSON.parse(JSON.stringify(s)))).toEqual(s);
  });
});

describe("what comes after", () => {
  it("a jump keeps the jobs jumped to before it and those put off", () => {
    expect(jumpTo({ front: [1], later: [2, 3] }, 3)).toEqual({ front: [3, 1], later: [2] });
  });
  it("is the next one down, else the first, and never one that is leaving", () => {
    const list = jobs([1, 2, 3, 4].map((n) => queueRow({ posting_id: 700 + n, title: String(n) })));
    expect(after(list, 702)).toBe(703);
    expect(after(list, 704)).toBe(701);
    expect(after(list, 702, new Set([702, 703]))).toBe(704);
    expect(after(list.slice(0, 1), 701)).toBeNull();
  });
});

describe("the work, in their words", () => {
  const long = "We build tools that people use every day, and we care about how they feel to use. ".repeat(5);
  it("starts after the heading that names it, with the markup gone and every word kept", () => {
    const body = `About us\n${long}\n\n## What you'll do\n* Build **careful** software\n* Ship it 0\\-2 times a week\n${long}`;
    const work = theWork(body);
    expect(work.found).toBe(true);
    expect(work.text.split("\n").slice(0, 2)).toEqual(["Build careful software", "Ship it 0-2 times a week"]);
  });
  it("reads a label and its text on one line, and skips a heading with nothing under it", () => {
    expect(theWork(`Responsibilities: design and build. ${long}`).text.startsWith("design and build.")).toBe(true);
    expect(theWork(`${long}\nThe role\nApply now.`)).toEqual({ found: false, text: `${long.trim()}\nThe role\nApply now.` });
  });
  it("does not take a sentence for a heading", () => {
    expect(theWork(`The role of our team in the company is to keep every part of the system honest. ${long}`).found).toBe(false);
  });
});
