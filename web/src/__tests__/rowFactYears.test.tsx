import { describe, expect, it } from "vitest";

import type { QueueRow } from "../api/types";
import { factFor } from "../lib/rowFact";
import { queueRow } from "../test/rows";

const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000 - 3_600_000).toISOString();
const applied = (n: number) => ({ job_id: 1, title: "Other role", applied_at: daysAgo(n), status: "applied" });
/** `n` plain rows and the one under test, so one fact is never a third of the list. */
const crowd = (target: QueueRow, n = 9): QueueRow[] => [target, ...Array.from({ length: n }, () => queueRow())];

describe("the years-asked row fact", () => {
  it("says Asks N+ years, tone plain", () => {
    const row = queueRow({ years_asked: 6 });
    expect(factFor(crowd(row))(row)).toEqual({ text: "Asks 6+ years", tone: "plain" });
  });

  it("sits after the blocker and before Applied here", () => {
    const blocked = queueRow({ status: "closed", years_asked: 6 });
    expect(factFor(crowd(blocked))(blocked)?.tone).toBe("blocker");
    const appliedHere = queueRow({ years_asked: 6, company_recent_applications: [applied(3)] });
    expect(factFor(crowd(appliedHere))(appliedHere)?.text).toBe("Asks 6+ years");
  });

  it("is shown only when the number is at least 1", () => {
    const one = queueRow({ years_asked: 1 });
    expect(factFor(crowd(one))(one)?.text).toBe("Asks 1+ years");
    const zero = queueRow({ years_asked: 0 });
    expect(factFor(crowd(zero))(zero)).toBeNull();
    const negative = queueRow({ years_asked: -2 });
    expect(factFor(crowd(negative))(negative)).toBeNull();
  });

  it("guards a row with no years_asked field, and one with null", () => {
    const control = queueRow({ years_asked: 6 });
    expect(factFor(crowd(control))(control)?.text).toBe("Asks 6+ years");
    const missing = queueRow();
    delete (missing as Partial<QueueRow>).years_asked;
    expect(() => factFor(crowd(missing))(missing)).not.toThrow();
    expect(factFor(crowd(missing))(missing)).toBeNull();
    const nulled = queueRow({ years_asked: null });
    expect(factFor(crowd(nulled))(nulled)).toBeNull();
  });

  it("counts the years fact WITH its digits: 40% at one number is dropped, 10% at another is kept", () => {
    const rows = [
      ...Array.from({ length: 4 }, () => queueRow({ years_asked: 5 })),
      queueRow({ years_asked: 8 }),
      ...Array.from({ length: 5 }, () => queueRow()),
    ];
    const of = factFor(rows);
    expect(rows.slice(0, 4).map((r) => of(r))).toEqual(rows.slice(0, 4).map(() => null));
    expect(of(rows[4] as QueueRow)?.text).toBe("Asks 8+ years");
  });

  it("falls through to the next fact when its years fact is dropped", () => {
    const rows = [
      ...Array.from({ length: 5 }, () => queueRow({ years_asked: 5 })),
      queueRow({ years_asked: 5, company_recent_applications: [applied(2)] }),
      queueRow({ years_asked: 8, company_recent_applications: [applied(2)] }),
      ...Array.from({ length: 5 }, () => queueRow()),
    ];
    // "Asks 5+ years" is 6 of 12 (dropped), "Asks 8+ years" and "Applied here" are each 1 of 12
    // (kept): the 5+ row falls through to its next fact while the 8+ row still shows its years.
    const of = factFor(rows);
    expect(rows.slice(0, 5).map((r) => of(r))).toEqual(rows.slice(0, 5).map(() => null));
    expect(of(rows[5] as QueueRow)?.text).toBe("Applied here 2 days ago");
    expect(of(rows[6] as QueueRow)?.text).toBe("Asks 8+ years");
  });
});
