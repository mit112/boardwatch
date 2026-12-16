import { describe, expect, it } from "vitest";

import type { QueueResponse, QueueRow, ReviewReason } from "../api/types";
import { queueResponse, queueRow } from "../test/rows";
import { isoDaysFromToday } from "./format";
import { groupsOf, jobViews, rowsForGroups } from "./jobViews";

const REASONS: (ReviewReason | null)[] = [
  "seniority_above_band",
  "seniority_judged_above_band",
  "unevaluated",
  "role_vetoed",
  "non_us_location",
  "experience_requirement",
];

/** A small deterministic generator, so a failure names its seed. */
function rng(seed: number): () => number {
  let s = seed >>> 0;
  return () => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0;
    return s / 2 ** 32;
  };
}

function randomQueue(seed: number): QueueResponse {
  const r = rng(seed);
  let id = seed * 1000;
  const pick = <T,>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)] as T;
  const row = (extra: Partial<QueueRow>): QueueRow =>
    queueRow({
      posting_id: ++id,
      ...pick([{ apply_route: "auto" as const }, { apply_route: "hand" as const }, { apply_route: "unresolved" as const }, {}]),
      follow_up: pick([null, isoDaysFromToday(-1), isoDaysFromToday(0), isoDaysFromToday(5)]),
      ...extra,
    });
  const n = (max: number) => Math.floor(r() * max);
  const rows = Array.from({ length: n(12) }, () => row({}));
  const manual = Array.from({ length: n(6) }, () => row({}));
  const review = Array.from({ length: n(14) }, () => row({ review_reason: pick(REASONS) }));
  const q = queueResponse(rows, review);
  return r() < 0.2 ? q : { ...q, manual };
}

const ids = (rows: QueueRow[]) => rows.map((row) => row.posting_id);
const view = (q: QueueResponse, id: string) => {
  const found = jobViews(q).find((v) => v.id === id);
  if (found === undefined) throw new Error(id);
  return found;
};

describe("jobViews", () => {
  it("names the six lists in two groups", () => {
    const vs = jobViews(queueResponse([]));
    expect(vs.map((v) => [v.id, v.label, v.group])).toEqual([
      ["next", "Next up", "To apply"],
      ["hand", "Apply by hand", "To apply"],
      ["auto", "Auto-apply", "To apply"],
      ["due", "Follow-ups due", "To apply"],
      ["senior", "Senior roles", "Kept apart"],
      ["aside", "Set aside", "Kept apart"],
    ]);
  });

  it("property: next, hand, senior and aside are disjoint and hold exactly rows + review + manual", () => {
    for (let seed = 1; seed <= 200; seed += 1) {
      const q = randomQueue(seed);
      const got = ["next", "hand", "senior", "aside"].flatMap((id) => ids(view(q, id).rows));
      const want = [...q.rows, ...q.review, ...(q.manual ?? [])].map((row) => row.posting_id);
      expect(new Set(got).size, `seed ${String(seed)}`).toBe(got.length);
      expect([...got].sort(), `seed ${String(seed)}`).toEqual([...want].sort());
    }
  });

  it("property: auto and due are views on the listed jobs, by the rules", () => {
    for (let seed = 1; seed <= 200; seed += 1) {
      const q = randomQueue(seed);
      const listed = [...q.rows, ...(q.manual ?? []), ...q.review];
      const auto = ids(view(q, "auto").rows);
      expect(auto, `seed ${String(seed)}`).toEqual(
        q.rows.filter((r) => r.apply_route === "auto").map((r) => r.posting_id),
      );
      const due = ids(view(q, "due").rows);
      const wantDue = listed
        .filter((r) => r.follow_up != null && r.follow_up <= isoDaysFromToday(0))
        .map((r) => r.posting_id);
      expect([...due].sort(), `seed ${String(seed)}`).toEqual([...wantDue].sort());
    }
  });

  it("keeps the server's order for next and hand, and puts only seniority reasons in senior", () => {
    const a = queueRow({ score: 1 });
    const b = queueRow({ score: 9 });
    const manual = queueRow();
    const s1 = queueRow({ review_reason: "seniority_above_band" });
    const s2 = queueRow({ review_reason: "seniority_judged_above_band" });
    const o = queueRow({ review_reason: "role_vetoed" });
    const q = { ...queueResponse([a, b], [o, s1, s2]), manual: [manual] };
    expect(ids(view(q, "next").rows)).toEqual(ids([a, b]));
    expect(ids(view(q, "hand").rows)).toEqual(ids([manual]));
    expect(ids(view(q, "senior").rows)).toEqual(ids([s1, s2]));
    expect(ids(view(q, "aside").rows)).toEqual(ids([o]));
  });

  it("treats a missing manual list as empty and a missing route as not automatic", () => {
    const row = queueRow();
    delete (row as Partial<QueueRow>).apply_route;
    const q = queueResponse([row]);
    delete (q as Partial<QueueResponse>).manual;
    expect(view(q, "hand").rows).toEqual([]);
    expect(view(q, "auto").rows).toEqual([]);
  });
});

describe("groupsOf", () => {
  const fresh = (run: number | null) => queueRow({ delivered_run_id: run });

  it("splits Next up into the newest run and the rest, indexed into the grouped rows", () => {
    const rows = [fresh(4), fresh(5), fresh(5), fresh(3), fresh(5)];
    const v = view(queueResponse(rows), "next");
    expect(groupsOf(v, 5)).toEqual([
      { label: "New since the last run", count: 3, start: 0 },
      { label: "Earlier, best first", count: 2, start: 3 },
    ]);
    const ordered = rowsForGroups(v, 5);
    expect(ordered.map((r) => r.delivered_run_id)).toEqual([5, 5, 5, 4, 3]);
    expect(ordered.slice(3).map((r) => r.posting_id)).toEqual([rows[0], rows[3]].map((r) => r?.posting_id));
  });

  it("omits an empty group", () => {
    const v = view(queueResponse([fresh(1), fresh(1)]), "next");
    expect(groupsOf(v, 2).map((g) => g.label)).toEqual(["Earlier, best first"]);
    expect(groupsOf(v, 1).map((g) => g.label)).toEqual(["New since the last run"]);
  });

  it("returns one unnamed group for every other list, and without a newest run", () => {
    const q = { ...queueResponse([fresh(5)], [queueRow({ review_reason: "unevaluated" })]), manual: [fresh(5)] };
    for (const id of ["hand", "auto", "due", "senior", "aside"]) expect(groupsOf(view(q, id), 5)).toEqual([]);
    expect(groupsOf(view(q, "next"), null)).toEqual([]);
  });
});
