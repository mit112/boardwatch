import { describe, expect, it } from "vitest";

import {
  appliedFact,
  closedSetsApart,
  appliedGroupOf,
  defaultAppliedList,
  groupApplied,
  shortAppliedDate,
} from "../lib/appliedGroups";
import { appliedRow } from "../test/rows";

describe("the applied groups", () => {
  it("puts interviews, offers and a due follow-up under Needs you now", () => {
    expect(appliedGroupOf(appliedRow({ status: "interviewing" }))).toBe("needs");
    expect(appliedGroupOf(appliedRow({ status: "offer" }))).toBe("needs");
    expect(appliedGroupOf(appliedRow({ follow_up: "2000-01-01" }))).toBe("needs");
  });

  it("keeps a follow-up that has not arrived in Waiting, and a due one above Quiet", () => {
    expect(appliedGroupOf(appliedRow({ follow_up: "2999-12-31" }))).toBe("waiting");
    expect(appliedGroupOf(appliedRow({ quiet: true, follow_up: "2000-01-01" }))).toBe("needs");
  });

  it("puts what the server calls quiet in Quiet, and rejected or withdrawn in Ended", () => {
    expect(appliedGroupOf(appliedRow({ quiet: true }))).toBe("quiet");
    expect(appliedGroupOf(appliedRow({ status: "rejected", quiet: true }))).toBe("ended");
    expect(appliedGroupOf(appliedRow({ status: "withdrawn" }))).toBe("ended");
  });

  it("splits a list without losing or repeating a row", () => {
    const rows = [
      appliedRow({ status: "offer" }),
      appliedRow(),
      appliedRow({ quiet: true }),
      appliedRow({ status: "rejected" }),
    ];
    const groups = groupApplied(rows);
    expect(Object.values(groups).map((g) => g.length)).toEqual([1, 1, 1, 1]);
  });
});

describe("the list to open on", () => {
  it("is Needs you now, else Waiting, else the first list with rows", () => {
    const of = (...rows: Parameters<typeof appliedRow>[0][]) =>
      defaultAppliedList(groupApplied(rows.map((row) => appliedRow(row))));
    expect(of({ status: "offer" }, {})).toBe("needs");
    expect(of({}, { status: "withdrawn" })).toBe("waiting");
    expect(of({ quiet: true }, { status: "withdrawn" })).toBe("quiet");
    expect(of({ status: "withdrawn" })).toBe("ended");
    expect(of()).toBe("waiting");
  });
});

describe("the date on a row", () => {
  const now = new Date(2026, 11, 15);
  it("has no year in this year and the year otherwise", () => {
    const thisYear = shortAppliedDate(appliedRow({ submitted_at: "2026-09-10T15:30:00" }), now);
    const before = shortAppliedDate(appliedRow({ submitted_at: "2025-09-10T15:30:00" }), now);
    expect(thisYear).not.toMatch(/2026/);
    expect(thisYear).toMatch(/10/);
    expect(before).toMatch(/2025/);
  });

  it("is blank for a bare interest and for a date nobody recorded", () => {
    expect(shortAppliedDate(appliedRow({ status: "interested" }), now)).toBe("");
    expect(shortAppliedDate(appliedRow({ submitted_at: null, created_at: null }), now)).toBe("");
  });
});

describe("the one fact on a row", () => {
  it("is what sets the row apart in its list", () => {
    const due = appliedRow({ follow_up: "2000-01-01" });
    expect(appliedFact(due, "needs", false)).toBe("Follow-up due");
    const offer = appliedRow({ status: "offer" });
    expect(appliedFact(offer, "needs", false)).toBe("Offer");
    const interviewing = appliedRow({ status: "interviewing" });
    expect(appliedFact(interviewing, "needs", false)).toBe("Interviewing");
    const rejected = appliedRow({ status: "rejected" });
    expect(appliedFact(rejected, "ended", false)).toBe("Rejected by employer");
    const withdrawn = appliedRow({ status: "withdrawn" });
    expect(appliedFact(withdrawn, "ended", false)).toBe("Withdrawn");
  });

  it("counts the days of a quiet row from its last record, and says nothing if none", () => {
    const at = new Date(Date.now() - 25 * 86_400_000).toISOString();
    const quiet = appliedRow({ quiet: true, last_activity_at: at });
    expect(appliedFact(quiet, "quiet", false)).toBe("25 days");
    const unknown = appliedRow({ quiet: true });
    expect(appliedFact(unknown, "quiet", false)).toBeNull();
  });

  it("is nothing in Waiting, but Not applied yet for an interest, and Closed only when rare", () => {
    const plain = appliedRow();
    expect(appliedFact(plain, "waiting", false)).toBeNull();
    const interested = appliedRow({ status: "interested" });
    expect(appliedFact(interested, "waiting", false)).toBe("Not applied yet");
    const closed = appliedRow({ posting_status: "closed" });
    const open = [appliedRow(), appliedRow(), appliedRow()];
    // One in four is below a third; one in three is not.
    expect(appliedFact(closed, "waiting", closedSetsApart([closed, ...open]))).toBe("Closed");
    expect(appliedFact(closed, "waiting", closedSetsApart([closed, ...open.slice(1)]))).toBeNull();
  });
});
