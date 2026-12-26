import type { Pay, QueueResponse, QueueRow, ReviewReason, Tier, TierReason } from "../api/types";
import { siteName } from "./applicationSite";
import { isFollowUpDue } from "./format";
import { REASON_PLAIN } from "./jobStatus";
import { UNCLEAR, placeKey, placeTexts, placesOf } from "./places";
import { REASONS, TIERS } from "./tiers";

/*
 * A session: what the reader decided to work on, and exactly which jobs that is.
 *
 * Inside one part, choices are "or". Between parts, "and". "Not" always wins. `pick` is the ONE
 * place that decides, and the queue on screen is always its answer for the current session, never
 * a copy kept beside it. The rules it keeps, each of which was once broken:
 *
 *   1. "New" is the posting date, and the day we found the job only when there is none.
 *   2. A repeat is the same company, title AND place. It is chosen after sorting, and a repeat of a
 *      job already decided stays away.
 *   3. A job a filter cannot read is left out aloud: `blindSpots` counts it.
 */

/* ------------------------------------------------------------------------------- what a job is */

/** The list a job belongs to. `hand` is the owner's own move; the last two never mix with the rest. */
export type Home = "next" | "hand" | "senior" | "aside";

export interface Job {
  id: number;
  row: QueueRow;
  home: Home;
  site: string;
  places: string[];
  placeText: string;
  /** Visa filings for computing jobs; 0 is "no record", never "does not sponsor". */
  filings: number;
  staffing: boolean;
  /** Days since it was posted, or since we found it when the employer gives no date. */
  age: number | null;
  /** `age` when the list was read. The order goes by it, so that time alone moves no job. */
  ageRead: number | null;
  /** Yearly, at the top of the range; an hourly rate counts 2,080 hours. Null: no range found. */
  topPay: number | null;
  kind: string;
}

const SENIOR: ReadonlySet<string> = new Set<ReviewReason>(["seniority_above_band", "seniority_judged_above_band"]);
const DAY_MS = 86_400_000;
const HOURS_A_YEAR = 2_080;

/** Whole days between two moments on the reader's own calendar. */
export function daysSince(iso: string | null | undefined, now: Date): number | null {
  const at = iso == null ? Number.NaN : Date.parse(iso);
  if (Number.isNaN(at)) return null;
  const midnight = (d: Date): number => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  return Math.max(0, Math.round((midnight(now) - midnight(new Date(at))) / DAY_MS));
}
/** The server's count, moved on in an open tab. In whole periods of 24 hours, as the server counts it:
 *  a list read again must not make a job younger. A server older than `posted_at` gives the count alone. */
function postedDays(counted: number, postedAt: string | null | undefined, now: Date): number {
  const at = postedAt == null ? Number.NaN : Date.parse(postedAt);
  return Number.isNaN(at) ? counted : Math.max(0, Math.floor((now.getTime() - at) / DAY_MS));
}

export const topPayOf = (pay: Pay | null | undefined): number | null =>
  pay == null ? null : pay.period === "hour" ? pay.high * HOURS_A_YEAR : pay.high;

/** The currency sign most of the jobs print. */
export function signOf(jobs: readonly Job[]): string {
  const counts = new Map<string, number>();
  for (const { row } of jobs) if (row.pay != null) counts.set(row.pay.sign, (counts.get(row.pay.sign) ?? 0) + 1);
  return [...counts].sort((a, b) => b[1] - a[1])[0]?.[0] ?? "$";
}

const ageOf = (row: QueueRow, now: Date): number | null =>
  row.posted_days == null ? daysSince(row.first_seen, now) : postedDays(row.posted_days, row.posted_at, now);

function jobOf(row: QueueRow, home: Home, now: Date): Job {
  const age = ageOf(row, now);
  return {
    id: row.posting_id,
    row,
    home,
    site: siteName(row.apply_url),
    places: placesOf(row),
    placeText: placeTexts(row).join(" ; ").toLowerCase(),
    filings: row.sponsor_seen?.computing_rows ?? 0,
    staffing: row.staffing === true,
    age,
    ageRead: age,
    topPay: topPayOf(row.pay),
    kind: [row.company.trim(), row.title.trim(), placeKey(row)].join("|").toLowerCase(),
  };
}

/** Every job the server lists, in its order, each in exactly one home. */
export function jobsOf(queue: QueueResponse, now: Date): Job[] {
  return [
    ...queue.rows.map((row) => jobOf(row, "next", now)),
    ...(queue.manual ?? []).map((row) => jobOf(row, "hand", now)),
    ...(queue.review ?? []).map((row) =>
      jobOf(row, row.review_reason != null && SENIOR.has(row.review_reason) ? "senior" : "aside", now),
    ),
  ];
}

/** The same jobs, later: each is as old as it is now, and never younger than when the list was read. */
export const aged = (jobs: readonly Job[], now: Date): Job[] =>
  jobs.map((job) => (job.ageRead === null ? job : { ...job, age: Math.max(job.ageRead, ageOf(job.row, now) ?? 0) }));

/* ------------------------------------------------------------------------------ what is asked for */

/** 1 is "this", -1 is "not this". */
export type Marks = Record<string, 1 | -1>;
export type Pool = "jobs" | "hand" | "auto" | "due" | "senior" | "aside";
export type Order = "best" | "new" | "pay" | "spon";

export interface Session {
  pool: Pool;
  tier: Marks;
  /** Why a job is in its tier. Each reason asks only about the jobs of its own tier. */
  tierWhy: Marks;
  /** Kinds of work the title names. `UNSAID` is a title that names none. */
  work: Marks;
  words: string;
  site: Marks;
  co: Marks;
  spon: number;
  place: Marks;
  found: number;
  /** In thousands a year. */
  pay: number;
  /** Keep the jobs that list no pay when `pay` asks for some. */
  loose: boolean;
  /** Every requirement read is met. */
  clean: boolean;
  /** Percent of the skills named that are on the résumé. */
  match: number;
  /** Why a job is set aside. Read only in that pool. */
  why: Marks;
  /** One of each repeated job. */
  repeats: boolean;
  order: Order;
}

export const EMPTY: Session = {
  pool: "jobs", tier: {}, tierWhy: {}, work: {}, words: "", site: {}, co: {}, spon: 0, place: {}, found: 0, pay: 0, loose: false,
  clean: false, match: 0, why: {}, repeats: true, order: "best",
};

/** A work mark for the titles that name no kind. */
export const UNSAID = "?";
export const kindsOf = (job: Job): string[] => (job.row.kinds === undefined || job.row.kinds.length === 0 ? [UNSAID] : job.row.kinds);
/** What the header's Gold opens. */
export const GOLD: Session = { ...EMPTY, tier: { gold: 1 } };

export const STARTUPS = "#yc";
export const STAFFING = "#staff";
/** A place mark that is typed words rather than a state. */
export const TYPED = "~";
const Y_COMBINATOR = "Y Combinator";

export const COMPANY_GROUPS: readonly { key: string; label: string; has: (job: Job) => boolean }[] = [
  { key: STARTUPS, label: "Y Combinator startups", has: (job) => job.site === Y_COMBINATOR },
  { key: STAFFING, label: "Staffing and consulting firms", has: (job) => job.staffing },
];
const groupOf = (key: string) => COMPANY_GROUPS.find((group) => group.key === key);

export const POOLS: Record<Pool, { noun: string; label: string; has: (job: Job) => boolean }> = {
  jobs: { noun: "jobs", label: "Jobs to apply to", has: (job) => job.home === "next" || job.home === "hand" },
  hand: { noun: "jobs to apply to by hand", label: "Apply by hand", has: (job) => job.home === "hand" },
  auto: { noun: "jobs auto-apply can send", label: "Auto-apply", has: (job) => job.home === "next" && job.row.apply_route === "auto" },
  due: { noun: "jobs to follow up", label: "Follow-ups due", has: (job) => isFollowUpDue(job.row.follow_up) },
  senior: { noun: "senior roles", label: "Senior roles", has: (job) => job.home === "senior" },
  aside: { noun: "jobs set aside", label: "Set aside", has: (job) => job.home === "aside" },
};

const split = (marks: Marks): [string[], string[]] => [
  Object.keys(marks).filter((key) => (marks[key] ?? 0) > 0),
  Object.keys(marks).filter((key) => (marks[key] ?? 0) < 0),
];
const passes = (marks: Marks, has: (key: string) => boolean): boolean => {
  const [wanted, unwanted] = split(marks);
  return !unwanted.some(has) && (wanted.length === 0 || wanted.some(has));
};
const inPlace = (job: Job, key: string): boolean =>
  key.startsWith(TYPED) ? job.placeText.includes(key.slice(TYPED.length)) : job.places.includes(key);

/** "backend, -java": the words wanted and the words not, lower case. */
export function wordsOf(text: string): [string[], string[]] {
  const all = text.toLowerCase().split(",").map((word) => word.trim()).filter((word) => word !== "");
  return [
    all.filter((word) => !word.startsWith("-")),
    all.filter((word) => word.startsWith("-")).map((word) => word.slice(1).trim()).filter((word) => word !== ""),
  ];
}

/* One test per part. Each reads only its own part of the session, so a part can be left out. */
export type Part = "pool" | "tier" | "work" | "words" | "site" | "co" | "spon" | "place" | "found" | "pay" | "more";
const TESTS: Record<Part, (job: Job, s: Session) => boolean> = {
  work: (job, s) => passes(s.work, (key) => kindsOf(job).includes(key)),
  tier: (job, s) => {
    const held = job.row.job_tier;
    if (!passes(s.tier, (key) => held?.tier === key)) return false;
    const own = Object.entries(s.tierWhy).filter(([key]) => held != null && REASONS[key as TierReason].tier === held.tier);
    return passes(Object.fromEntries(own), (key) => held?.reason === key);
  },
  pool: (job, s) =>
    POOLS[s.pool].has(job) && (s.pool !== "aside" || passes(s.why, (key) => job.row.review_reason === key)),
  words: (job, s) => {
    const [wanted, unwanted] = wordsOf(s.words);
    const title = job.row.title.toLowerCase();
    return !unwanted.some((word) => title.includes(word)) && (wanted.length === 0 || wanted.some((word) => title.includes(word)));
  },
  site: (job, s) => passes(s.site, (key) => job.site === key),
  co: (job, s) => passes(s.co, (key) => groupOf(key)?.has(job) ?? job.row.company === key),
  spon: (job, s) => job.filings >= s.spon,
  place: (job, s) => passes(s.place, (key) => inPlace(job, key)),
  found: (job, s) => s.found === 0 || (job.age !== null && job.age <= s.found),
  pay: (job, s) => s.pay === 0 || (job.topPay === null ? s.loose : job.topPay >= s.pay * 1000),
  more: (job, s) => {
    const checks = job.row.checks;
    if (s.clean && (checks == null || checks.met === 0 || checks.open > 0)) return false;
    return s.match === 0 || (job.row.coverage != null && job.row.coverage * 100 >= s.match);
  },
};
const PARTS = Object.keys(TESTS) as Part[];

/** Gold first, then a top employer's job that asks for a year (owner, 2026-12-26), then every other. */
const hurry = ({ row }: Job): number => (row.job_tier?.tier === "gold" ? 2 : row.job_tier?.reason === "top_a_year" ? 1 : 0);
const byAge = (a: Job, b: Job): number => (a.ageRead ?? Infinity) - (b.ageRead ?? Infinity) || 0;
/** `best` is the server's order, with the jobs of `hurry` moved to the front of it. */
export const ORDERS: Record<Order, { label: string; by: (a: Job, b: Job) => number }> = {
  best: { label: "the best new jobs first, then best match", by: (a, b) => hurry(b) - hurry(a) },
  new: { label: "newest first", by: byAge },
  pay: { label: "highest pay first", by: (a, b) => (b.topPay ?? 0) - (a.topPay ?? 0) },
  spon: { label: "biggest sponsors first", by: (a, b) => b.filings - a.filings },
};

/** Kinds of job decided on this screen, each with the jobs that were decided. */
export type Decided = ReadonlyMap<string, readonly number[]>;
/** Whether another copy of this job was decided. The job itself, back by Undo, is no repost of its own. */
const isRepost = (job: Job, decided: Decided): boolean => decided.get(job.kind)?.some((id) => id !== job.id) ?? false;

export interface Ask {
  jobs: readonly Job[];
  session: Session;
  decided: Decided;
  /** Only the jobs one run delivered: the address of a run's jobs, from the Runs page. */
  run?: number | null;
}

/** Exactly the jobs of the session, in its order. `without` leaves one part of it out. */
export function pick({ jobs, session, decided, run = null }: Ask, without?: Part): Job[] {
  const kept = jobs.filter(
    (job) =>
      (run === null || job.row.delivered_run_id === run) &&
      PARTS.every((part) => part === without || TESTS[part](job, session)),
  );
  kept.sort(ORDERS[session.order].by);
  if (!session.repeats) return kept;
  const seen = new Set<string>();
  return kept.filter((job) => {
    if (seen.has(job.kind) || isRepost(job, decided)) return false;
    seen.add(job.kind);
    return true;
  });
}

/** For each choice of one part, how many jobs the session would hold with that choice alone. A repeat
 *  is folded inside each choice, as `pick` folds it, so the count shown is the count got. */
export function tally(ask: Ask, part: Part | undefined, read: (job: Job) => string[]): Map<string, number> {
  const { session, decided } = ask;
  const found = new Map<string, Set<string | number>>();
  for (const job of pick({ ...ask, session: { ...session, repeats: false } }, part)) {
    if (session.repeats && isRepost(job, decided)) continue;
    for (const key of read(job)) {
      const held = found.get(key) ?? new Set();
      found.set(key, held.add(session.repeats ? job.kind : job.id));
    }
  }
  return new Map([...found].map(([key, held]) => [key, held.size]));
}

/* ---------------------------------------------------------------------------- what it left out */

export interface BlindSpot {
  part: Part;
  count: number;
  /** The reason, after "N jobs left out because ". */
  because: [one: string, many: string];
  /** The change that would put them in, when there is one. */
  include?: Partial<Session>;
}

/** Jobs left out because a filter could not read them, not because it read a "no". */
export function blindSpots(ask: Ask): BlindSpot[] {
  const { session: s } = ask;
  const spots: BlindSpot[] = [];
  const unread = (part: Part, blind: (job: Job) => boolean): number =>
    pick(ask, part).filter((job) => !TESTS[part](job, s) && blind(job)).length;
  const add = (part: Part, count: number, because: BlindSpot["because"], include?: Partial<Session>): void => {
    if (count > 0) spots.push({ part, count, because, ...(include === undefined ? {} : { include }) });
  };
  if (s.pay > 0 && !s.loose) {
    // Counted as the change it offers, so the button adds exactly this many.
    const more = pick({ ...ask, session: { ...s, loose: true } }).length - pick(ask).length;
    add("pay", more, ["we found no pay range in it", "we found no pay range in them"], { loose: true });
  }
  if (split(s.place)[0].length > 0) {
    const include = { place: { ...s.place, [UNCLEAR]: 1 as const } };
    const more = pick({ ...ask, session: { ...s, ...include } }).length - pick(ask).length;
    add("place", more, ["we could not read where it is", "we could not read where they are"], include);
  }
  if (split(s.work)[0].length > 0) {
    const include = { work: { ...s.work, [UNSAID]: 1 as const } };
    const more = pick({ ...ask, session: { ...s, ...include } }).length - pick(ask).length;
    add("work", more, ["its title does not say what kind of work it is", "their titles do not say what kind of work it is"], include);
  }
  if (split(s.tier)[0].length > 0) {
    add("tier", unread("tier", (job) => job.row.job_tier == null), [
      "only jobs to apply to by hand have a tier",
      "only jobs to apply to by hand have a tier",
    ]);
  }
  if (s.spon > 0) {
    add("spon", unread("spon", (job) => job.filings === 0), [
      "we have no visa record for the company, which may still sponsor",
      "we have no visa record for the company, which may still sponsor",
    ]);
  }
  if (s.found > 0) {
    add("found", unread("found", (job) => job.age === null), ["it has no date", "they have no date"]);
  }
  // Two rules in one part. A job one of them read as a "no" is no blind spot of the other.
  const noNeed = ({ row }: Job): boolean => s.clean && (row.checks == null || row.checks.met + row.checks.open === 0);
  const noSkill = ({ row }: Job): boolean => s.match > 0 && row.coverage == null;
  const saidNo = (job: Job): boolean =>
    (s.clean && !noNeed(job) && !TESTS.more(job, { ...s, match: 0 })) ||
    (s.match > 0 && !noSkill(job) && !TESTS.more(job, { ...s, clean: false }));
  add("more", unread("more", (job) => !saidNo(job) && noNeed(job)), [
    "we could not read a requirement in it",
    "we could not read a requirement in them",
  ]);
  add("more", unread("more", (job) => !saidNo(job) && !noNeed(job) && noSkill(job)), [
    "it names no skill we know",
    "they name no skill we know",
  ]);
  return spots;
}

/* -------------------------------------------------------------------------------- in words */

export const join = (items: string[], word: string): string =>
  items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} ${word} ${items.at(-1) ?? ""}`;
const few = (items: string[], word: string): string =>
  items.length > 3 ? join([...items.slice(0, 2), `${String(items.length - 2)} more`], word) : join(items, word);
const phrase = (marks: Marks, any: string, name: (key: string) => string = (key) => key): string => {
  const [wanted, unwanted] = split(marks);
  const head = wanted.length === 0 ? any : few(wanted.map(name), "or");
  return unwanted.length === 0 ? head : `${head} except ${few(unwanted.map(name), "and")}`;
};

export const companyName = (key: string): string => groupOf(key)?.label.replace(/^S/, "s") ?? key;
export const placeName = (key: string): string =>
  key === UNCLEAR ? "places we could not read" : key.startsWith(TYPED) ? `“${key.slice(TYPED.length)}”` : key;
export const kindName = (key: string): string => (key === UNSAID ? "Title does not say" : key);
const tierName = (key: string): string => TIERS[key as Tier].label.toLowerCase();
export const tierReasonName = (key: string): string => REASONS[key as TierReason].short;
export const reasonName = (key: string): string => REASON_PLAIN[key as ReviewReason]?.next ?? key;

export const FOUND: Record<number, string> = {
  0: "any time", 1: "since yesterday", 3: "in the last 3 days", 7: "in the last week", 14: "in the last 2 weeks",
};

/** The parts of the sentence, in the order it reads. */
export type Slot = Part | "order";
/** The words of one part. `sign` is the currency sign the jobs print. */
export function wordsFor(slot: Slot, s: Session, sign = "$"): string {
  switch (slot) {
    case "pool":
      return s.pool === "aside" && Object.keys(s.why).length > 0
        ? `jobs set aside (${phrase(s.why, "any reason", reasonName).toLowerCase()})`
        : POOLS[s.pool].noun;
    case "tier": {
      const which = phrase(s.tier, "any tier", tierName);
      return Object.keys(s.tierWhy).length === 0
        ? which
        : `${which} (${phrase(s.tierWhy, "any reason", (key) => tierReasonName(key).toLowerCase())})`;
    }
    case "work": {
      const kind = (key: string): string => (key === UNSAID ? "unnamed" : key === key.toUpperCase() ? key : key.toLowerCase());
      return `${phrase(s.work, "any", kind)} work`;
    }
    case "words": {
      const [wanted, unwanted] = wordsOf(s.words);
      const all = [...wanted, ...unwanted.map((word) => `not ${word}`)];
      return all.length === 0 ? "any kind of" : `“${all.join(", ")}”`;
    }
    case "site":
      return phrase(s.site, "any site");
    case "co":
      return phrase(s.co, "any company", companyName);
    case "spon":
      return s.spon >= 100 ? "with a big visa record" : s.spon > 0 ? "known to sponsor visas" : "with any visa history";
    case "place":
      return phrase(s.place, "anywhere", placeName);
    case "found":
      return FOUND[s.found] ?? `in the last ${String(s.found)} days`;
    case "pay":
      return s.pay > 0 ? `${sign}${String(s.pay)}k or more` : "anything";
    case "more": {
      const all = [s.clean ? "nothing left to check" : "", s.match > 0 ? `${String(s.match)}% of the skills` : ""];
      return join(all.filter((text) => text !== ""), "and") || "no other rules";
    }
    case "order":
      return ORDERS[s.order].label;
  }
}

/** Whether a part of the session is as it starts, and so asks for nothing. */
export const isQuiet = (slot: Slot, s: Session): boolean => wordsFor(slot, s) === wordsFor(slot, EMPTY);

const SHORT_ORDER: Slot[] = ["pool", "tier", "work", "words", "site", "co", "spon", "place", "found", "pay", "more", "order"];
/** The session as one short line: what the bar above the job says, and a saved session's name. */
export function shortName(s: Session, sign = "$"): string {
  const said = SHORT_ORDER.filter((slot) => !isQuiet(slot, s)).map((slot) => {
    if (slot === "pool") return s.pool === "aside" ? wordsFor(slot, s).replace(/^jobs s/, "S") : POOLS[s.pool].label;
    if (slot === "tier" || slot === "work") return wordsFor(slot, s).replace(/^./, (letter) => letter.toUpperCase());
    if (slot === "spon") return s.spon >= 100 ? "big visa sponsors" : "known visa sponsors";
    if (slot === "found") return wordsFor(slot, s).replace("in the ", "");
    if (slot === "pay") return wordsFor(slot, s, sign) + (s.loose ? " or not listed" : "");
    return wordsFor(slot, s, sign);
  });
  if (!s.repeats) said.push("repeats shown");
  return said.length === 0 ? "All jobs" : said.join(" · ");
}

export const same = (a: Session, b: Session): boolean => canonical(a) === canonical(b);
const canonical = (s: Session): string =>
  JSON.stringify(
    (Object.keys(EMPTY) as (keyof Session)[]).map((key) => {
      const value = s[key];
      return typeof value === "object" ? Object.entries(value).sort(([a], [b]) => (a < b ? -1 : 1)) : value;
    }),
  );

/* ----------------------------------------------------------------------- the reader's own order */

/** What the reader moved by hand: jobs jumped to, and jobs put off. */
export interface Moves {
  front: readonly number[];
  later: readonly number[];
}
export const NO_MOVES: Moves = { front: [], later: [] };

/** The session's jobs in the order they come up. It never adds or drops one. */
export function arrange(jobs: readonly Job[], moves: Moves): Job[] {
  const byId = new Map(jobs.map((job) => [job.id, job]));
  const take = (ids: readonly number[]): Job[] =>
    ids.flatMap((id) => {
      const job = byId.get(id);
      byId.delete(id);
      return job === undefined ? [] : [job];
    });
  const front = take(moves.front);
  const later = take(moves.later);
  return [...front, ...byId.values(), ...later];
}
/** The job comes to the front; every job passed stays behind it. */
export const jumpTo = (moves: Moves, id: number): Moves => ({
  front: [id, ...moves.front.filter((other) => other !== id)],
  later: moves.later.filter((other) => other !== id),
});
export const putOff = (moves: Moves, id: number): Moves => ({
  front: moves.front.filter((other) => other !== id),
  later: [...moves.later.filter((other) => other !== id), id],
});
/** The job that takes over when `leaving` go: the next one down, else the first. */
export function after(list: readonly Job[], id: number, leaving: ReadonlySet<number> = new Set([id])): number | null {
  const at = list.findIndex((job) => job.id === id);
  const next = list.slice(at + 1).find((job) => !leaving.has(job.id)) ?? list.find((job) => !leaving.has(job.id));
  return next?.id ?? null;
}

/* ------------------------------------------------------------------------------------- storage */

/** A stored session, or the empty one. Storage can hold anything, and an older shape lacks parts. */
export function readSession(value: unknown): Session {
  if (typeof value !== "object" || value === null) return EMPTY;
  const held = value as Record<string, unknown>;
  const marks = (raw: unknown): Marks =>
    typeof raw === "object" && raw !== null
      ? Object.fromEntries(Object.entries(raw).filter((entry): entry is [string, 1 | -1] => entry[1] === 1 || entry[1] === -1))
      : {};
  const known = (raw: unknown, names: object): Marks =>
    Object.fromEntries(Object.entries(marks(raw)).filter(([key]) => Object.hasOwn(names, key)));
  const number = (raw: unknown): number => (typeof raw === "number" && Number.isFinite(raw) && raw > 0 ? raw : 0);
  return {
    pool: typeof held["pool"] === "string" && Object.hasOwn(POOLS, held["pool"]) ? (held["pool"] as Pool) : EMPTY.pool,
    tier: known(held["tier"], TIERS),
    tierWhy: known(held["tierWhy"], REASONS),
    work: marks(held["work"]),
    words: typeof held["words"] === "string" ? held["words"] : "",
    site: marks(held["site"]),
    co: marks(held["co"]),
    spon: number(held["spon"]),
    place: marks(held["place"]),
    found: number(held["found"]),
    pay: number(held["pay"]),
    loose: held["loose"] === true,
    clean: held["clean"] === true,
    match: number(held["match"]),
    why: marks(held["why"]),
    repeats: held["repeats"] !== false,
    order: typeof held["order"] === "string" && Object.hasOwn(ORDERS, held["order"]) ? (held["order"] as Order) : EMPTY.order,
  };
}
