import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Freshness, QueueDetail, QueueRow } from "../api/types";
import { DetailPane } from "../components/DetailPane";
import { QueueRowItem } from "../components/QueueRowItem";
import { formatDateWithYear } from "../lib/format";
import { isApplyFirst } from "../lib/jobStatus";
import { queueRow, withoutFields } from "../test/rows";

/*
 * T402: a lead states three facts about its dates in words, on the row and in the pane: the
 * employer's date was reset, the posting reopened, and an earlier posting with its title here
 * closed. Facts, never warnings (D-745): no "ghost", no "risk", and the lead's standing is unchanged.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  openPdf: vi.fn(),
  revealFolder: vi.fn(),
}));

const CLOSED_AT = "2026-11-10T04:00:00+00:00";
const ALL: Freshness = { employer_date_reset_days: 12, reopened: 2, reposted_after_close: CLOSED_AT };
const NONE: Freshness = { employer_date_reset_days: null, reopened: 0, reposted_after_close: null };
const LINES = [
  "Employer date reset; first seen 12 days earlier",
  "Reopened 2 times",
  `A posting with this title here closed on ${formatDateWithYear(CLOSED_AT)}`,
];

function renderRow(row: QueueRow) {
  return render(
    <QueueRowItem
      row={row}
      selected={false}
      active={false}
      collapsing={false}
      onSelect={() => undefined}
    />,
  );
}

function renderPane(row: QueueRow) {
  const detail: QueueDetail = {
    row,
    jd_body: "We build and operate the systems that move every request.",
    requirements: [],
    board_target: null,
  };
  return render(
    <DetailPane
      detail={detail}
      loading={false}
      error={null}
      answers={null}
      onClose={() => undefined}
      onApplied={() => undefined}
      onSkip={() => undefined}
      onReport={() => undefined}
      onFollowUp={() => undefined}
      onToast={() => undefined}
    />,
  );
}

describe("the list row", () => {
  it("states each cue in words, with the explanation one hover away", () => {
    renderRow(queueRow({ freshness: ALL }));
    for (const line of LINES) {
      expect(screen.getByText(line).getAttribute("title")).toMatch(/dates/);
    }
  });

  it("uses the singular for one", () => {
    renderRow(queueRow({ freshness: { ...NONE, employer_date_reset_days: 1, reopened: 1 } }));
    screen.getByText("Employer date reset; first seen 1 day earlier");
    screen.getByText("Reopened once");
  });

  it("says nothing when there is no cue, or when an older server omits the key", () => {
    const { container } = renderRow(queueRow({ freshness: NONE }));
    expect(container.textContent).not.toMatch(/date reset|Reopened|closed on/);
    const older = renderRow(withoutFields(queueRow(), ["freshness"]));
    expect(older.container.textContent).not.toMatch(/date reset|Reopened|closed on/);
  });
});

describe("the pane", () => {
  it("states the same cues as the row", () => {
    renderPane(queueRow({ freshness: ALL }));
    for (const line of LINES) screen.getByText(line);
  });
});

describe("facts, never warnings or holds", () => {
  it("never uses the words ghost or risk", () => {
    const { container } = renderRow(queueRow({ freshness: ALL }));
    renderPane(queueRow({ freshness: ALL }));
    expect(container.textContent).not.toMatch(/ghost|risk/i);
    expect(document.body.textContent).not.toMatch(/ghost|risk/i);
  });

  it("leaves a lead that would be applied first applied first", () => {
    const clean = { judge_verdict: "eligible" } as const;
    expect(isApplyFirst(queueRow(clean))).toBe(true);
    expect(isApplyFirst(queueRow({ ...clean, freshness: ALL }))).toBe(true);
  });
});
