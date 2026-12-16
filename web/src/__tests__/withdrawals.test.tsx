import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getWithdrawals: vi.fn() }));

import { getWithdrawals } from "../api/client";
import { Withdrawals } from "../components/Withdrawals";

it("keeps pulled-back and declined withdrawals apart and shows each reason", async () => {
  vi.mocked(getWithdrawals).mockResolvedValue({
    withdrawals: [
      {
        application_id: 1,
        kind: "after_applying",
        withdrawn_at: "2026-11-02T12:00:00+00:00",
        days_after_applying: 1.5,
        note: "role filled",
        job_id: 10,
        posting_id: 10,
        title: "SWE",
        company: "Acme",
      },
      {
        application_id: 2,
        kind: "before_applying",
        withdrawn_at: "2026-11-01T12:00:00+00:00",
        days_after_applying: null,
        note: null,
        job_id: 11,
        posting_id: 11,
        title: "Research study",
        company: "Acme",
      },
    ],
  });
  render(<Withdrawals />);
  const section = await screen.findByRole("region", { name: "Withdrawn" });
  expect(
    within(section).getByText("1 pulled back after applying, 1 declined before sending."),
  ).toBeDefined();
  expect(
    within(section).getByText(/1\.5 days after applying/),
  ).toBeDefined();
  expect(within(section).getByText("role filled")).toBeDefined();
  expect(within(section).getByText("No reason recorded.")).toBeDefined();
});

it("re-reads the withdrawals when the applied list reloads", async () => {
  vi.mocked(getWithdrawals).mockClear();
  vi.mocked(getWithdrawals).mockResolvedValue({ withdrawals: [] });
  const first: unknown[] = [];
  const { rerender } = render(<Withdrawals refresh={first} />);
  await vi.waitFor(() => expect(getWithdrawals).toHaveBeenCalledTimes(1));
  rerender(<Withdrawals refresh={[]} />);
  await vi.waitFor(() => expect(getWithdrawals).toHaveBeenCalledTimes(2));
});

it("draws ten withdrawals at rest, and the rest behind Show all", async () => {
  vi.mocked(getWithdrawals).mockResolvedValue({
    withdrawals: Array.from({ length: 12 }, (_, at) => ({
      application_id: at + 1,
      kind: "after_applying" as const,
      withdrawn_at: "2026-11-02T12:00:00+00:00",
      days_after_applying: 1,
      note: null,
      job_id: at + 1,
      posting_id: at + 1,
      title: `Role ${String(at)}`,
      company: "Acme",
    })),
  });
  render(<Withdrawals />);
  const section = await screen.findByRole("region", { name: "Withdrawn" });
  expect(within(section).getAllByRole("listitem")).toHaveLength(10);
  fireEvent.click(within(section).getByRole("button", { name: "Show all 12" }));
  expect(within(section).getAllByRole("listitem")).toHaveLength(12);
  // The longer caveat is in a disclosure that is closed at rest.
  expect(section.querySelector("details")?.open).toBe(false);
});
