import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import type { WaitingRow } from "../api/types";

vi.mock("../api/client", () => ({ getWaiting: vi.fn(), markApplied: vi.fn(), unapply: vi.fn() }));

import { getWaiting, markApplied, unapply } from "../api/client";
import { WaitingPage } from "../routes/WaitingPage";

const row = (over: Partial<WaitingRow>): WaitingRow => ({
  posting_id: 1,
  title: "Software Engineer",
  company: "Acme",
  location: "Boston, MA",
  found_days: 45,
  posted_days: 50,
  apply_url: "https://jobs.example.com/1",
  ...over,
});
const answer = (rows: WaitingRow[], available = true) => ({ available, run_id: available ? 9 : null, rows });

beforeEach(() => {
  vi.mocked(getWaiting).mockReset();
  vi.mocked(markApplied).mockReset();
  vi.mocked(unapply).mockReset();
});

it("lists the older jobs in the server's order and says how old each is", async () => {
  vi.mocked(getWaiting).mockResolvedValue(
    answer([row({ posting_id: 7, title: "Second by name" }), row({ posting_id: 3, title: "First by id", posted_days: null, location: null })]),
  );
  render(<WaitingPage push={vi.fn()} />);
  const items = within(await screen.findByRole("list", { name: "Older jobs" })).getAllByRole("listitem");
  expect(items.map((item) => item.textContent)).toEqual([
    expect.stringMatching(/^Second by nameAcme · Boston, MAFound 45 days ago, posted 50 days ago/),
    expect.stringMatching(/^First by idAcmeFound 45 days agoOpen job page/),
  ]);
});

it("offers no link for an address that is not http", async () => {
  vi.mocked(getWaiting).mockResolvedValue(answer([row({ apply_url: "javascript:alert(1)" })]));
  render(<WaitingPage push={vi.fn()} />);
  await screen.findByRole("list", { name: "Older jobs" });
  expect(screen.queryByRole("link")).toBeNull();
});

it("records an application, reads the list again, and can take it back", async () => {
  vi.mocked(getWaiting).mockResolvedValueOnce(answer([row({ posting_id: 42 })])).mockResolvedValue(answer([]));
  vi.mocked(markApplied).mockResolvedValue({ outcome: "created", job_id: 1 } as never);
  vi.mocked(unapply).mockResolvedValue({ outcome: "reverted", job_id: 1 } as never);
  const push = vi.fn();
  render(<WaitingPage push={push} />);
  fireEvent.click(await screen.findByRole("button", { name: "I applied to Software Engineer, Acme" }));
  expect(await screen.findByText("No older job is waiting.")).toBeTruthy();
  expect(markApplied).toHaveBeenCalledWith(42);
  (push.mock.calls[0]?.[0] as { undo: () => void }).undo();
  await waitFor(() => {
    expect(getWaiting).toHaveBeenCalledTimes(3);
  });
  expect(unapply).toHaveBeenCalledWith(42);
});

it("tells a list no run has written from an empty one, and from a search that finds nothing", async () => {
  vi.mocked(getWaiting).mockResolvedValue(answer([], false));
  const first = render(<WaitingPage push={vi.fn()} />);
  expect(await screen.findByText(/written by the nightly run/)).toBeTruthy();
  first.unmount();
  vi.mocked(getWaiting).mockResolvedValue(answer([row({})]));
  render(<WaitingPage push={vi.fn()} />);
  fireEvent.change(await screen.findByRole("searchbox"), { target: { value: "zebra" } });
  expect(screen.getByText("No older job matches that search.")).toBeTruthy();
});
