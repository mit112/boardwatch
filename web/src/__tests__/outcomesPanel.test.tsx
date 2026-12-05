import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getOutcomes: vi.fn() }));

import { getOutcomes } from "../api/client";
import type { OutcomeRate, OutcomeSegmentRow, Outcomes } from "../api/types";
import { OutcomesPanel } from "../components/OutcomesPanel";

/*
 * T399: the Applied page's Outcomes panel draws T398's report. The expected cells are written
 * from the fixture by hand: 4 of 10 is 40% with the Wilson 95% interval 17%-69% (rounded from
 * 0.1682-0.6873, the values T398's tests check), and a segment under the 10-application floor
 * shows k of n and no percentage at all.
 */

const UNDER: OutcomeRate = { k: 3, n: 7, rate: null, ci: null };
const NONE: OutcomeRate = { k: 0, n: 0, rate: null, ci: null };

function row(segment: string, over: Partial<OutcomeSegmentRow>): OutcomeSegmentRow {
  return {
    segment,
    applications: 0,
    in_flight: 0,
    resolved: 0,
    responded: NONE,
    interviewed: NONE,
    offer: NONE,
    ...over,
  };
}

function report(over: Partial<Outcomes> = {}): Outcomes {
  return {
    applications: 22,
    in_flight: 5,
    resolved: 17,
    no_snapshot: 2,
    withdrawn_left_out: 1,
    overall: { responded: NONE, interviewed: NONE, offer: NONE },
    days_to_answer: {
      median_days: 4.5,
      n: 6,
      still_waiting: 12,
      catch_up_excluded: 1,
      timing_unknown: 2,
    },
    segments: {
      "score band": [
        row("0.2-0.4", {
          applications: 9,
          in_flight: 2,
          resolved: 7,
          responded: UNDER,
          interviewed: { k: 0, n: 7, rate: null, ci: null },
          offer: { k: 0, n: 7, rate: null, ci: null },
        }),
        row("0.6-0.8", {
          applications: 13,
          in_flight: 3,
          resolved: 10,
          responded: { k: 4, n: 10, rate: 0.4, ci: [0.1682, 0.6873] },
          interviewed: { k: 1, n: 10, rate: 0.1, ci: [0.0179, 0.4042] },
          offer: { k: 0, n: 10, rate: 0, ci: [0, 0.2775] },
        }),
      ],
      lane: [
        row("apply", {
          applications: 21,
          in_flight: 4,
          resolved: 17,
          // Wilson 95% for 7/17 and 0/17, worked by hand: [0.2161, 0.6400] and [0, 0.1843].
          responded: { k: 7, n: 17, rate: 7 / 17, ci: [0.2161, 0.64] },
          interviewed: { k: 0, n: 17, rate: 0, ci: [0, 0.1843] },
          offer: { k: 0, n: 17, rate: 0, ci: [0, 0.1843] },
        }),
        // Every application in this lane is still in flight: no resolved one, so no cell.
        row("review", { applications: 1, in_flight: 1, resolved: 0 }),
      ],
    },
    headline: {
      top: "0.6-0.8",
      bottom: "0.2-0.4",
      verdict: "not distinguishable at this n",
      text: "Top score band (0.6-0.8) vs bottom (0.2-0.4), among resolved applications: responded 40.0% [16.8%-68.7%] of 10, 3 in flight vs 3 of 7 (too few for a rate, 2 in flight); not distinguishable at this n.",
    },
    rules: {
      no_response_after_days: 21,
      rate_floor: 10,
      compare_floor: 20,
      catch_up_days: 7,
      score_bands: ["0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0"],
    },
    ...over,
  };
}

function cells(table: HTMLElement): string[][] {
  return within(table)
    .getAllByRole("row")
    .map((r) => Array.from(r.querySelectorAll("th, td"), (c) => c.textContent ?? ""));
}

beforeEach(() => {
  vi.clearAllMocks();
});

it("shows a rate and its interval over the floor, and only k of n under it", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Outcomes" });
  const table = within(panel).getByRole("table", { name: "Outcomes by score band" });
  expect(cells(table)).toEqual([
    ["Score band", "Resolved", "In flight", "Responded", "Interviewed", "Offer"],
    ["0.2-0.4", "7", "2", "3 of 7", "0 of 7", "0 of 7"],
    ["0.6-0.8", "10", "3", "40% (17–69%)", "10% (2–40%)", "0% (0–28%)"],
  ]);
  expect(
    within(panel).getByText(
      "Under 10 resolved applications a cell shows k of n, not a rate; — means none is resolved yet. Each rate's range is its Wilson 95% interval. Two segments differ only when each has 20 resolved and the ranges do not overlap.",
    ),
  ).toBeDefined();
});

it("states the headline, the in-flight count and what the median leaves out", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Outcomes" });
  expect(within(panel).getByText(report().headline.text)).toBeDefined();
  expect(
    within(panel).getByText(
      "In flight: 5 (no answer yet, under 21 days old; in no rate). 17 resolved of 22 applications.",
    ),
  ).toBeDefined();
  expect(
    within(panel).getByText(
      "Median days to an answer: 4.5 (n = 6). Left out: 12 still waiting, 1 same-day entry recorded late, 2 with no submission time.",
    ),
  ).toBeDefined();
  expect(
    within(panel).getByText(
      '2 have no record of what was sent, so they sit in the segment "unknown".',
    ),
  ).toBeDefined();
});

it("switches the table to another segment through a labelled select", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const select = await screen.findByLabelText("Segment by");
  fireEvent.change(select, { target: { value: "lane" } });
  const table = screen.getByRole("table", { name: "Outcomes by lane" });
  expect(cells(table).slice(1)).toEqual([
    ["apply", "17", "4", "41% (22–64%)", "0% (0–18%)", "0% (0–18%)"],
    ["review", "0", "1", "—", "—", "—"],
  ]);
});

it("says plainly when nothing has been recorded as applied", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(
    report({ applications: 0, in_flight: 0, resolved: 0, segments: {} }),
  );
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Outcomes" });
  expect(within(panel).queryByRole("table")).toBeNull();
  expect(within(panel).getByText(/No application is recorded as applied yet/)).toBeDefined();
});

it("says so when the report cannot be loaded", async () => {
  vi.mocked(getOutcomes).mockRejectedValue(new Error("503 from /api/outcomes"));
  render(<OutcomesPanel />);
  expect(await screen.findByText("Outcomes could not be loaded.")).toBeDefined();
});
