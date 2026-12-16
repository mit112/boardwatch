import { describe, expect, it } from "vitest";

import { appliedGroupOf, groupApplied } from "../lib/appliedGroups";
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
