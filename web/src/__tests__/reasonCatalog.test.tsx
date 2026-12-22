import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ReviewReason } from "../api/types";
import { QueueRowItem } from "../components/QueueRowItem";
import { REASON_PLAIN } from "../lib/jobStatus";
import { needsYou } from "../lib/needsYou";
import { REVIEW_REASON_LABELS } from "../lib/reviewReasons";
import { queueResponse, queueRow } from "../test/rows";

/*
 * One reason, one set of words. The chip that filters by a reason, the group that holds its jobs
 * and the list row that names it must print the SAME text, for every reason in the closed catalog.
 * The expected text is spelled out below from the redesign plan's vocabulary for the reasons whose
 * wording the owner ruled on, and every other reason is checked against the catalog's one source.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(),
  getApplied: vi.fn(),
  getDetail: vi.fn(),
  getAnswers: vi.fn(),
  getRuns: vi.fn(),
  getFunnel: vi.fn(),
  markApplied: vi.fn(),
  markSkipped: vi.fn(),
  unskip: vi.fn(),
  unapply: vi.fn(),
  report: vi.fn(),
  unreport: vi.fn(),
  revealFolder: vi.fn(),
  openPdf: vi.fn(),
}));

import { getQueue } from "../api/client";
import { App } from "../App";

beforeEach(() => {
  vi.useRealTimers();
  window.sessionStorage.clear();
});
afterEach(() => {
  vi.clearAllMocks();
});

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

  it("reads the same in the group heading and in the list row", () => {
    const rows = REASONS.map((reason) => queueRow({ review_reason: reason, status: "open" }));
    const groups = needsYou(queueResponse([], rows), []);
    for (const reason of REASONS) {
      const expected = REVIEW_REASON_LABELS[reason];
      expect(groups.find((g) => g.key === `held:${reason}`)?.heading).toBe(expected);

      const { unmount } = render(
        <QueueRowItem
          row={queueRow({ review_reason: reason, status: "open" })}
          selected={false}
          active={false}
          collapsing={false}
          onSelect={() => undefined}
        />,
      );
      expect(screen.getAllByText(expected).length).toBeGreaterThan(0);
      unmount();
    }
  });

  it("reads the same on the filter chip", async () => {
    const held = REASONS.map((reason) => queueRow({ review_reason: reason }));
    vi.mocked(getQueue).mockResolvedValue(queueResponse([queueRow()], held));
    render(<App />);
    await screen.findByRole("grid", { name: "No check held these back" });
    const group = screen.getByRole("group", { name: "Filter by review reason" });
    for (const reason of REASONS) {
      const chip = within(group).getByRole("button", {
        name: `${REVIEW_REASON_LABELS[reason]} 1 — show only these`,
      });
      expect(chip).toBeTruthy();
    }
  });
});
