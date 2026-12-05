import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { CompanyRecentApplication, QueueDetail, QueueRow } from "../api/types";
import { DetailPane } from "../components/DetailPane";
import { QueueRowItem } from "../components/QueueRowItem";
import { formatDateWithYear } from "../lib/format";
import { isApplyFirst } from "../lib/jobStatus";
import { queueRow, withoutFields } from "../test/rows";

/*
 * T401: a lead says, in words, how many OTHER roles at its employer the owner applied to in the last
 * 30 days, and the pane lists them. A neutral fact (D-731: a note, never a hold), so the wording
 * never warns and the lead's standing does not change.
 *
 * Dates go through `formatDateWithYear`, as in the T125 tests: they render in the runner's zone.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  openPdf: vi.fn(),
  revealFolder: vi.fn(),
}));

const PLATFORM: CompanyRecentApplication = {
  job_id: 71,
  title: "Platform Engineer",
  applied_at: "2026-11-30T15:00:00+00:00",
  status: "applied",
};
const DATA: CompanyRecentApplication = {
  job_id: 72,
  title: "Data Engineer",
  applied_at: "2026-11-20T15:00:00+00:00",
  status: "rejected",
};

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

describe("the list row", () => {
  it("says how many other roles, in words", () => {
    renderRow(queueRow({ company_recent_applications: [PLATFORM, DATA] }));
    const note = screen.getByText("Applied to 2 other roles here in 30 days");
    // Text, never colour alone (SC 1.4.1), with the explanation one hover away.
    expect(note.getAttribute("title")).toMatch(/last 30 days/);
  });

  it("uses the singular for one", () => {
    renderRow(queueRow({ company_recent_applications: [PLATFORM] }));
    screen.getByText("Applied to 1 other role here in 30 days");
  });

  it("says nothing when the list is empty, or when an older server omits it", () => {
    renderRow(queueRow({ company_recent_applications: [] }));
    expect(screen.queryByText(/other roles? here/)).toBeNull();
    renderRow(withoutFields(queueRow(), ["company_recent_applications"]));
    expect(screen.queryByText(/other roles? here/)).toBeNull();
  });
});

describe("the pane", () => {
  it("lists each role with its date and status", () => {
    renderPane(queueRow({ company_recent_applications: [PLATFORM, DATA] }));
    const summary = screen.getByText("Applied to 2 other roles here in 30 days");
    // A native disclosure, as the twin note's: every entry is reachable by keyboard and in the tree.
    expect(summary.tagName).toBe("SUMMARY");
    const list = summary.closest("details");
    if (list === null) throw new Error("the note is not a disclosure");
    const entries = Array.from(list.querySelectorAll("li"), (item) => item.textContent);
    expect(entries).toEqual([
      `Platform Engineer · ${formatDateWithYear(PLATFORM.applied_at)} · applied`,
      `Data Engineer · ${formatDateWithYear(DATA.applied_at)} · rejected by employer`,
    ]);
  });

  it("renders nothing when the list is empty", () => {
    renderPane(queueRow({ company_recent_applications: [] }));
    expect(screen.queryByText(/other roles? here/)).toBeNull();
  });
});

describe("a note, never a hold", () => {
  it("leaves a lead that would be applied first applied first", () => {
    const clean = { judge_verdict: "eligible" } as const;
    expect(isApplyFirst(queueRow(clean))).toBe(true);
    expect(isApplyFirst(queueRow({ ...clean, company_recent_applications: [PLATFORM, DATA] }))).toBe(
      true,
    );
  });
});
