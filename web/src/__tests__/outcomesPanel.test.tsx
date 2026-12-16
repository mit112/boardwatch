import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getOutcomes: vi.fn(), getFastRejections: vi.fn() }));

import { getFastRejections, getOutcomes } from "../api/client";
import type { OutcomeRate, OutcomeSegmentRow, Outcomes } from "../api/types";
import { OutcomesPanel } from "../components/OutcomesPanel";

/*
 * T399: the Applied page's Outcomes panel draws T398's report. The expected cells are written
 * from the fixture by hand: 4 of 10 is 40.0% with the Wilson 95% interval 16.8%-68.7% (from
 * 0.1682-0.6873, the values T398's tests check), and a segment under the 10-application floor
 * shows k of n and no percentage at all. One decimal, as T398's headline, so two intervals that
 * do not overlap never print as touching.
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
  vi.mocked(getFastRejections).mockResolvedValue({
    window_hours: 48,
    wording: "possible unstated requirement",
    listed: 0,
    with_evaluation: 0,
    without_evaluation: 0,
    historical_evaluation: 0,
    families: [],
    rows: [],
  });
});

it("draws the fast rejections as their own panel beside Answers, not inside it", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  const fast = await screen.findByRole("region", { name: "Rejected within two days" });
  expect(panel.contains(fast)).toBe(false);
});

it("shows a rate and its interval over the floor, and only a count of n under it", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  const table = within(panel).getByRole("table", { name: "Answers by score" });
  expect(cells(table)).toEqual([
    ["Score", "Counted", "No answer yet", "Responded", "Interviewed", "Offer"],
    ["0.2-0.4", "7", "2", "3 of 7", "0 of 7", "0 of 7"],
    ["0.6-0.8", "10", "3", "40.0% (16.8%–68.7%)", "10.0% (1.8%–40.4%)", "0.0% (0.0%–27.8%)"],
  ]);
  expect(
    within(panel).getByText(
      'Under 10 counted applications a cell shows "3 of 8", not a rate; — means none is counted yet. Each rate\'s range is its 95% interval. Two groups differ only when each has 20 counted and the ranges do not overlap.',
    ),
  ).toBeDefined();
});

it("states the headline, the in-flight count and what the median leaves out", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  // One short sentence at rest; the rest is in the closed "How this is counted".
  expect(within(panel).getByText("5 have no answer yet and are not counted.")).toBeDefined();
  expect(within(panel).getByText(report().headline.text)).toBeDefined();
  expect(
    within(panel).getByText(
      "No answer yet: under 21 days old with no reply, so in no rate. 17 counted of 22 applications.",
    ),
  ).toBeDefined();
  expect(
    within(panel).getByText(
      "Median days to an answer: 4.5 (n = 6). Left out: 12 still waiting, 1 same-day entry recorded late, 2 with no submission time.",
    ),
  ).toBeDefined();
  expect(
    within(panel).getByText(
      '2 have no record of what was sent, so they sit in the group "unknown".',
    ),
  ).toBeDefined();
});

it("switches the table to another group through a labelled select", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(report());
  render(<OutcomesPanel />);
  const select = await screen.findByLabelText("Group by");
  fireEvent.change(select, { target: { value: "lane" } });
  const table = screen.getByRole("table", { name: "Answers by lane" });
  expect(cells(table).slice(1)).toEqual([
    ["apply", "17", "4", "41.2% (21.6%–64.0%)", "0.0% (0.0%–18.4%)", "0.0% (0.0%–18.4%)"],
    ["review", "0", "1", "—", "—", "—"],
  ]);
});

it("says plainly when nothing has been recorded as applied", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(
    report({ applications: 0, in_flight: 0, resolved: 0, withdrawn_left_out: 0, segments: {} }),
  );
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  expect(within(panel).queryByRole("table")).toBeNull();
  expect(within(panel).getByText(/No application is recorded as applied yet/)).toBeDefined();
});

it("says so when the report cannot be loaded", async () => {
  vi.mocked(getOutcomes).mockRejectedValue(new Error("503 from /api/outcomes"));
  render(<OutcomesPanel />);
  expect(await screen.findByText("Answers could not be loaded.")).toBeDefined();
});

it("recovers from a failed read when the applied list reloads", async () => {
  // One 503 (a busy store during a run) must not hold the panel on its error until a page reload.
  vi.mocked(getOutcomes).mockRejectedValueOnce(new Error("503 from /api/outcomes"));
  const { rerender } = render(<OutcomesPanel refresh={1} />);
  expect(await screen.findByText("Answers could not be loaded.")).toBeDefined();
  vi.mocked(getOutcomes).mockResolvedValueOnce(report());
  await act(async () => {
    rerender(<OutcomesPanel refresh={2} />);
    await Promise.resolve();
  });
  expect(await screen.findByText("5 have no answer yet and are not counted.")).toBeDefined();
  expect(screen.queryByText("Answers could not be loaded.")).toBeNull();
});

it("separates two ranges whole percentages would print as touching", async () => {
  // Lower bound 0.2045 vs upper bound 0.2040: they do not overlap, and must not both read 20%.
  const top: OutcomeRate = { k: 10, n: 20, rate: 0.5, ci: [0.2045, 0.7] };
  const bottom: OutcomeRate = { k: 1, n: 20, rate: 0.05, ci: [0.01, 0.204] };
  vi.mocked(getOutcomes).mockResolvedValue(
    report({
      segments: {
        "score band": [
          row("0.2-0.4", { applications: 20, resolved: 20, responded: bottom }),
          row("0.8-1.0", { applications: 20, resolved: 20, responded: top }),
        ],
      },
    }),
  );
  render(<OutcomesPanel />);
  const table = await screen.findByRole("table", { name: "Answers by score" });
  // Both groups count 20 and have no job waiting, so those columns say nothing and are not drawn:
  // the responded cell is the second.
  expect(cells(table).slice(1).map((r) => r[1])).toEqual([
    "5.0% (1.0%–20.4%)",
    "50.0% (20.5%–70.0%)",
  ]);
});

it("re-reads the report when the applied list reloads", async () => {
  vi.mocked(getOutcomes).mockResolvedValueOnce(report());
  const { rerender } = render(<OutcomesPanel refresh={1} />);
  await screen.findByText("5 have no answer yet and are not counted.");
  vi.mocked(getOutcomes).mockResolvedValueOnce(report({ in_flight: 4, resolved: 18 }));
  await act(async () => {
    rerender(<OutcomesPanel refresh={2} />);
    await Promise.resolve();
  });
  expect(await screen.findByText("4 have no answer yet and are not counted.")).toBeDefined();
  expect(vi.mocked(getOutcomes)).toHaveBeenCalledTimes(2);
});

it("reads every number in its lines from the report's rules, singular where it is one", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(
    report({
      no_snapshot: 1,
      days_to_answer: {
        median_days: null,
        n: 0,
        still_waiting: 1,
        catch_up_excluded: 1,
        timing_unknown: 0,
      },
      rules: {
        no_response_after_days: 30,
        rate_floor: 5,
        compare_floor: 15,
        catch_up_days: 7,
        score_bands: [],
      },
    }),
  );
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  for (const line of [
    "No answer yet: under 30 days old with no reply, so in no rate. 17 counted of 22 applications.",
    "Median days to an answer: — (n = 0). Left out: 1 still waiting, 1 same-day entry recorded late, 0 with no submission time.",
    '1 has no record of what was sent, so it sits in the group "unknown".',
    'Under 5 counted applications a cell shows "3 of 8", not a rate; — means none is counted yet. Each rate\'s range is its 95% interval. Two groups differ only when each has 15 counted and the ranges do not overlap.',
  ]) {
    expect(within(panel).getByText(line)).toBeDefined();
  }
});

it("says withdrawn applications are left out when nothing else is applied", async () => {
  vi.mocked(getOutcomes).mockResolvedValue(
    report({ applications: 0, in_flight: 0, resolved: 0, withdrawn_left_out: 2, segments: {} }),
  );
  render(<OutcomesPanel />);
  const panel = await screen.findByRole("region", { name: "Answers" });
  expect(
    within(panel).getByText(
      "No application is recorded as applied now.",
    ),
  ).toBeDefined();
  // The count of what is left out is kept, in the closed "How this is counted".
  expect(within(panel).getByText("2 withdrawn are left out of this report.")).toBeDefined();
});
