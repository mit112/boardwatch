import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getJudgeAgreement: vi.fn() }));

import { getJudgeAgreement } from "../api/client";
import { JudgeAgreementPanel } from "../components/JudgeAgreementPanel";

it("draws the newest run's matrix per lane and the current splits", async () => {
  vi.mocked(getJudgeAgreement).mockResolvedValue({
    lanes: {
      final_gate: [
        {
          run_id: 2853,
          total: 6,
          agree: 3,
          cells: [
            { deterministic: "eligible", llm: "eligible", count: 2 },
            { deterministic: "uncertain", llm: "uncertain", count: 1 },
            { deterministic: "uncertain", llm: "eligible", count: 2 },
            { deterministic: "none", llm: "ineligible", count: 1 },
          ],
        },
        { run_id: 2851, total: 4, agree: 1, cells: [] },
      ],
    },
    final_gate_splits: 1,
    split_rules: [
      { rule_id: "experience_years:scoped_years_preferred", count: 1 },
    ],
    splits: [
      {
        posting_id: 7,
        title: "SWE",
        company: "Acme",
        deterministic: "uncertain",
        llm: "eligible",
      },
    ],
  });
  render(<JudgeAgreementPanel />);
  const panel = await screen.findByRole("region", {
    name: "Rules and review",
  });
  expect(within(panel).getByText(/Run 2853: agreed on 3 of 6\./)).toBeDefined();
  // The percentages are one line chart with the newest value in words; the numbers stay readable.
  expect(within(panel).getByText("50% newest")).toBeDefined();
  expect(within(panel).getByText(/Last 2 runs: 50% · 25%/)).toBeDefined();
  expect(
    within(panel).getByRole("img", { name: /last 2 runs, newest first: 50% · 25%/ }),
  ).toBeDefined();
  const matrix = within(panel).getByRole("table", {
    name: "Run 2853 agreement",
  });
  expect(
    within(matrix)
      .getAllByRole("row")
      .map((r) => r.textContent),
  ).toEqual([
    "Rules \\ reviewEligibleUncertainIneligible",
    "Eligible200",
    "Uncertain210",
    "No rule verdict001",
  ]);
  expect(
    within(panel).getByRole("link", { name: "SWE" }).getAttribute("href"),
  ).toBe("#/queue?lead=7");
  // Title and company on one line, the two verdicts in their own short columns.
  const split = within(panel).getByRole("link", { name: "SWE" }).closest("tr") as HTMLElement;
  expect(split.textContent).toBe("SWE · AcmeUncertainEligible");
});

it("draws nothing when no LLM verdicts exist", async () => {
  vi.mocked(getJudgeAgreement).mockResolvedValue({
    lanes: {},
    final_gate_splits: 0,
    split_rules: [],
    splits: [],
  });
  const { container } = render(<JudgeAgreementPanel />);
  await Promise.resolve();
  expect(container.textContent).toBe("");
});

it("draws ten differing jobs at rest and the rest on request", async () => {
  vi.mocked(getJudgeAgreement).mockResolvedValue({
    lanes: { final_gate: [{ run_id: 1, total: 4, agree: 1, cells: [] }] },
    final_gate_splits: 14,
    split_rules: [],
    splits: Array.from({ length: 14 }, (_, i) => ({
      posting_id: i + 1,
      title: `Job ${String(i + 1)}`,
      company: "Acme",
      deterministic: "eligible",
      llm: "ineligible",
    })),
  });
  render(<JudgeAgreementPanel />);
  const table = await screen.findByRole("table", { name: "Latest splits" });
  expect(within(table).getAllByRole("row")).toHaveLength(11);
  fireEvent.click(screen.getByRole("button", { name: "Show all 14" }));
  expect(within(table).getAllByRole("row")).toHaveLength(15);
});
