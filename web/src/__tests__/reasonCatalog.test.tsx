import { describe, expect, it } from "vitest";

import type { ReviewReason } from "../api/types";
import { REASON_PLAIN } from "../lib/jobStatus";
import { needsYou } from "../lib/needsYou";
import { REVIEW_REASON_LABELS } from "../lib/reviewReasons";
import { reasonName } from "../lib/session";
import { queueResponse, queueRow } from "../test/rows";

/*
 * One reason, one set of words. The filter that offers a reason and the group that holds its jobs
 * must print the SAME text, for every reason in the closed catalog.
 * The expected text is spelled out below from the redesign plan's vocabulary for the reasons whose
 * wording the owner ruled on, and every other reason is checked against the catalog's one source.
 */

const REASONS = Object.keys(REASON_PLAIN) as ReviewReason[];

describe("one reason catalog", () => {
  it("holds the seventeen reasons, spelled out", () => {
    expect(REASONS).toHaveLength(17);
    expect(new Set(REASONS.map((r) => REASON_PLAIN[r].next)).size).toBe(17);
  });

  it("words the owner ruled on are exact", () => {
    expect(REVIEW_REASON_LABELS.role_unconfirmed).toBe("Not sure it is your kind of job");
    expect(REVIEW_REASON_LABELS.unevaluated).toBe("Not evaluated yet");
    expect(REVIEW_REASON_LABELS.non_us_location).toBe("Location is outside the US");
  });

  it("reads the same in the group heading and in the filter", () => {
    const rows = REASONS.map((reason) => queueRow({ review_reason: reason, status: "open" }));
    const groups = needsYou(queueResponse([], rows), []);
    for (const reason of REASONS) {
      const expected = REVIEW_REASON_LABELS[reason];
      expect(groups.find((g) => g.key === `held:${reason}`)?.heading).toBe(expected);
      expect(reasonName(reason)).toBe(expected);
    }
  });
});
