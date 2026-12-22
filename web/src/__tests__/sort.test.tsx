import { describe, expect, it } from "vitest";

import { sortAppliedRows, type AppliedSortState } from "../lib/sort";
import { appliedRow } from "../test/rows";

/*
 * The null-last rule: a null is ABSENCE, not a low value, so it sorts to the END in BOTH directions.
 * Each case holds exactly one null, so folding it into "smallest" or "largest" fails one of the two.
 */
const dates = (direction: AppliedSortState["direction"]): (string | null)[] =>
  sortAppliedRows(
    ["2026-12-05", null, "2026-12-09", "2026-12-01"].map((follow_up) => appliedRow({ follow_up })),
    { key: "follow_up", direction },
  ).map((row) => row.follow_up ?? null);

describe("sortAppliedRows", () => {
  it("keeps an absent value last, up and down", () => {
    expect(dates("asc")).toEqual(["2026-12-01", "2026-12-05", "2026-12-09", null]);
    expect(dates("desc")).toEqual(["2026-12-09", "2026-12-05", "2026-12-01", null]);
  });
});
