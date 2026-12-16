import { describe, expect, it } from "vitest";

import type { QueueRow } from "../api/types";
import { queueRow } from "../test/rows";
import { isoDaysFromToday } from "./format";
import { factFor } from "./rowFact";

const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000 - 3_600_000).toISOString();
const applied = (n: number) => ({ job_id: 1, title: "Other role", applied_at: daysAgo(n), status: "applied" });
/** `n` plain rows and the one under test, so one fact is never a third of the list. */
const crowd = (target: QueueRow, n = 9): QueueRow[] => [target, ...Array.from({ length: n }, () => queueRow())];

describe("factFor", () => {
  it("shows nothing for a row with nothing apart", () => {
    const rows = crowd(queueRow());
    expect(factFor(rows)(rows[0] as QueueRow)).toBeNull();
  });

  it("words a confirmed blocker in 24 characters or fewer, tone blocker", () => {
    for (const patch of [
      { status: "closed" as const },
      { verdict: "ineligible" as const },
      { judge_verdict: "ineligible" as const },
    ]) {
      const rows = crowd(queueRow(patch));
      const fact = factFor(rows)(rows[0] as QueueRow);
      expect(fact?.tone).toBe("blocker");
      expect((fact?.text ?? "").length).toBeLessThanOrEqual(24);
      expect((fact?.text ?? "").length).toBeGreaterThan(0);
    }
  });

  it("says how many days ago the reader applied at the same employer", () => {
    const rows = crowd(queueRow({ company_recent_applications: [applied(27), applied(40)] }));
    expect(factFor(rows)(rows[0] as QueueRow)).toEqual({ text: "Applied here 27 days ago", tone: "plain" });
    const one = crowd(queueRow({ company_recent_applications: [applied(1)] }));
    expect(factFor(one)(one[0] as QueueRow)?.text).toBe("Applied here 1 day ago");
  });

  it("says Follow up today, or the date", () => {
    const today = crowd(queueRow({ follow_up: isoDaysFromToday(0) }));
    expect(factFor(today)(today[0] as QueueRow)?.text).toBe("Follow up today");
    const later = crowd(queueRow({ follow_up: "2031-03-09" }));
    expect(factFor(later)(later[0] as QueueRow)?.text).toBe("Follow up Mar 9");
  });

  it("says No résumé when there is none", () => {
    const rows = crowd(queueRow({ pdf_available: false }));
    expect(factFor(rows)(rows[0] as QueueRow)?.text).toBe("No résumé");
  });

  it("picks one fact, in the order blocker, applied, follow up, résumé", () => {
    const all = queueRow({
      status: "closed",
      company_recent_applications: [applied(3)],
      follow_up: isoDaysFromToday(0),
      pdf_available: false,
    });
    const rows = crowd(all);
    expect(factFor(rows)(all)?.tone).toBe("blocker");
    const noBlocker = crowd(queueRow({ company_recent_applications: [applied(3)], follow_up: isoDaysFromToday(0), pdf_available: false }));
    expect(factFor(noBlocker)(noBlocker[0] as QueueRow)?.text).toBe("Applied here 3 days ago");
    const last = crowd(queueRow({ follow_up: isoDaysFromToday(0), pdf_available: false }));
    expect(factFor(last)(last[0] as QueueRow)?.text).toBe("Follow up today");
  });

  it("never says Reads senior, even when every row is senior", () => {
    const rows = Array.from({ length: 6 }, () =>
      queueRow({ review_reason: "seniority_above_band", judge_seniority_above_band: true }),
    );
    const of = factFor(rows);
    expect(rows.map((r) => of(r))).toEqual(rows.map(() => null));
  });

  it("guards a server that sends none of the fields", () => {
    const row = queueRow();
    delete (row as Partial<QueueRow>).follow_up;
    delete (row as Partial<QueueRow>).company_recent_applications;
    expect(() => factFor(crowd(row))(row)).not.toThrow();
  });

  describe("a fact on more than a third of the rows is dropped for all of them", () => {
    it("drops it above a third and keeps it at exactly a third", () => {
      const rows = Array.from({ length: 9 }, (_, i) => queueRow({ pdf_available: i >= 3 ? true : false }));
      expect(rows.map((r) => factFor(rows)(r)?.text ?? null).filter(Boolean)).toHaveLength(3);
      const over = Array.from({ length: 9 }, (_, i) => queueRow({ pdf_available: i >= 4 }));
      expect(over.map((r) => factFor(over)(r))).toEqual(over.map(() => null));
    });

    it("ignores the numbers when it counts: 4 of 9 rows at different ages are one fact", () => {
      const rows = [
        ...[5, 6, 7, 8].map((n) => queueRow({ company_recent_applications: [applied(n)] })),
        ...Array.from({ length: 5 }, () => queueRow()),
      ];
      const of = factFor(rows);
      expect(rows.map((r) => of(r))).toEqual(rows.map(() => null));
    });

    it("falls through to the next fact when the first one is dropped", () => {
      const rows = [
        ...Array.from({ length: 4 }, () => queueRow({ company_recent_applications: [applied(2)], pdf_available: false })),
        ...Array.from({ length: 6 }, () => queueRow()),
      ];
      // Both facts sit on 4 of 10 rows: both are dropped, so none is shown.
      const of = factFor(rows);
      expect(rows.map((r) => of(r))).toEqual(rows.map(() => null));
      const mixed = [
        ...Array.from({ length: 4 }, () => queueRow({ company_recent_applications: [applied(2)], pdf_available: false })),
        queueRow({ pdf_available: false }),
        ...Array.from({ length: 5 }, () => queueRow()),
      ];
      // "No résumé" is on 5 of 10 (dropped), "Applied here" on 4 of 10 (dropped).
      expect(mixed.map((r) => factFor(mixed)(r))).toEqual(mixed.map(() => null));
      const keep = [
        queueRow({ company_recent_applications: [applied(2)], pdf_available: false }),
        queueRow({ pdf_available: false }),
        ...Array.from({ length: 8 }, () => queueRow()),
      ];
      // "No résumé" is 2 of 10, "Applied here" 1 of 10: both kept; the first wins.
      expect(factFor(keep)(keep[0] as QueueRow)?.text).toBe("Applied here 2 days ago");
      expect(factFor(keep)(keep[1] as QueueRow)?.text).toBe("No résumé");
    });
  });
});
