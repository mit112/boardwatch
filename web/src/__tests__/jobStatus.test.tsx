import { describe, expect, it } from "vitest";

import type { RequirementView, ReviewReason } from "../api/types";
import {
  REASON_PLAIN,
  classifyRequirements,
  requirementState,
} from "../lib/jobStatus";

/*
 * The invariants the redesign promises about STATUS, tested as the promises are worded:
 *
 *   - an unknown requirement is never satisfied and never unmet, however it is presented.
 *
 * The expected values are written out by hand from those sentences, not computed by calling the
 * helper under test a second time.
 */

function requirement(overrides: Partial<RequirementView> = {}): RequirementView {
  return {
    requirement: "1+ years of professional experience",
    covered: false,
    rule: "experience.min_years",
    disposition: "unknown",
    profile_field: null,
    quote: "1+ years of professional experience",
    rationale: null,
    ...overrides,
  };
}

describe("requirement states", () => {
  it("never reads an unknown requirement as unmet, though the wire says covered:false", () => {
    // `covered` is `disposition == "met"` server-side, so an unknown arrives as covered:false —
    // exactly the shape that used to be listed under "Missing".
    const unknown = requirement({ covered: false, disposition: "unknown" });
    expect(requirementState(unknown)).toBe("unconfirmed");

    const sorted = classifyRequirements([unknown]);
    expect(sorted.unconfirmed).toEqual([unknown]);
    expect(sorted.unmet).toEqual([]);
    expect(sorted.satisfied).toEqual([]);
  });

  it("keeps met, unmet and unknown in three separate groups", () => {
    const met = requirement({ requirement: "A", covered: true, disposition: "met" });
    const unmet = requirement({ requirement: "B", covered: false, disposition: "unmet" });
    const unknown = requirement({ requirement: "C", covered: false, disposition: "unknown" });
    const sorted = classifyRequirements([met, unmet, unknown]);
    expect(sorted.satisfied.map((item) => item.requirement)).toEqual(["A"]);
    expect(sorted.unmet.map((item) => item.requirement)).toEqual(["B"]);
    expect(sorted.unconfirmed.map((item) => item.requirement)).toEqual(["C"]);
  });

  it("never treats a missing disposition as a passed check, even when covered is true", () => {
    // A rule row with no disposition was not assessed. `covered: true` must not rescue it.
    const odd = requirement({ covered: true, disposition: null });
    expect(requirementState(odd)).toBe("not_assessed");
    expect(classifyRequirements([odd]).satisfied).toEqual([]);
  });

  it("keeps résumé keywords out of the eligibility groups entirely", () => {
    const keyword = requirement({
      requirement: "kubernetes",
      covered: false,
      rule: null,
      disposition: null,
      quote: null,
    });
    const sorted = classifyRequirements([keyword]);
    // A résumé keyword missing from the résumé is not an unmet requirement of the job.
    expect(sorted.unmet).toEqual([]);
    expect(sorted.unconfirmed).toEqual([]);
    expect(sorted.keywordsAbsent).toEqual([keyword]);
  });
});

describe("review reasons", () => {
  it("has a plain sentence for every review reason the server can send", () => {
    // The map is `Record<ReviewReason, …>`, so the compiler enforces coverage; this pins that no
    // entry is empty, which the compiler cannot see.
    for (const [reason, words] of Object.entries(REASON_PLAIN)) {
      expect(words.next.length, reason).toBeGreaterThan(8);
      expect(words.detail.length, reason).toBeGreaterThan(20);
    }
    const reasons = Object.keys(REASON_PLAIN) as ReviewReason[];
    expect(reasons).toHaveLength(18);
  });
});
