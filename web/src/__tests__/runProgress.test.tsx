import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { RunStatusDoc, RunStatusResponse } from "../api/types";
import { formatSpan, runStatusView } from "../lib/runStatus";

vi.mock("../api/client", () => ({ getRunStatus: vi.fn() }));

import { getRunStatus } from "../api/client";
import { RunProgress } from "../components/RunProgress";

function doc(over: Partial<RunStatusDoc> = {}): RunStatusDoc {
  return {
    run_id: 2934,
    state: "running",
    alive: true,
    started_at: "2026-12-01T10:00:00+00:00",
    updated_at: "2026-12-01T11:12:00+00:00",
    ended_at: null,
    fatal: null,
    stages: [
      { name: "scan", seconds: 6720 },
      { name: "eligibility", seconds: 137 },
    ],
    active: [
      {
        stage: "tailor",
        done: 63,
        total: 100,
        elapsed_seconds: 1500,
        remaining_seconds: 880,
        item: "Stripe",
      },
    ],
    write_failures: 0,
    ...over,
  };
}

function serve(response: RunStatusResponse) {
  vi.mocked(getRunStatus).mockResolvedValue(response);
}

afterEach(() => {
  vi.clearAllMocks();
});

it("reads the file's states: none, unreadable, live, killed and ended", () => {
  expect(runStatusView({ run_status: null }).kind).toBe("none");
  expect(runStatusView({ run_status: { unreadable: "bad json" } }).kind).toBe("unreadable");
  expect(runStatusView({ run_status: doc() }).kind).toBe("running");
  expect(runStatusView({ run_status: doc({ alive: false }) }).kind).toBe("stopped");
  expect(runStatusView({ run_status: doc({ state: "ok", alive: false }) }).kind).toBe("ended");
  expect(runStatusView({ run_status: doc({ state: "failed", alive: false }) }).kind).toBe("ended");
});

it("spans read in the unit that fits", () => {
  expect(formatSpan(35)).toBe("35 s");
  expect(formatSpan(880)).toBe("15 min");
  expect(formatSpan(4320)).toBe("1 h 12 min");
  expect(formatSpan(7200)).toBe("2 h");
});

it("shows a live run's stage, count, item, time left and finished stages", async () => {
  serve({ run_status: doc() });
  render(<RunProgress />);
  const bar = await screen.findByRole("progressbar", { name: "tailor progress" });
  expect(bar.getAttribute("aria-valuenow")).toBe("63");
  expect(bar.getAttribute("aria-valuemax")).toBe("100");
  const panel = screen.getByRole("region", { name: "Run in progress" });
  expect(panel.textContent).toContain("Run 2934 started");
  expect(panel.textContent).toContain("63 / 100");
  expect(panel.textContent).toContain("Stripe");
  expect(panel.textContent).toContain("about 15 min left");
  expect(panel.textContent).toContain("scan 1 h 52 min");
  expect(panel.textContent).toContain("eligibility 2 min");
});

it("says a run whose process is gone stopped, in words, not with a bar that never moves", async () => {
  serve({ run_status: doc({ alive: false }) });
  render(<RunProgress />);
  const heading = await screen.findByRole("heading", { name: /Stopped:.*Run 2934 did not finish/ });
  expect(heading).toBeTruthy();
  expect(screen.queryByRole("progressbar")).toBeNull();
  expect(screen.getByRole("region", { name: "Run in progress" }).textContent).toContain(
    "The last stage it finished was eligibility.",
  );
});

it("says an unreadable status out loud", async () => {
  serve({ run_status: { unreadable: "run status could not be read: bad json" } });
  render(<RunProgress />);
  expect(await screen.findByText(/could not be read, so whether a run is going is unknown/)).toBeTruthy();
});

it("shows nothing when no run is going or the last one ended", async () => {
  serve({ run_status: doc({ state: "ok", alive: false }) });
  const { container } = render(<RunProgress />);
  await vi.waitFor(() => {
    expect(getRunStatus).toHaveBeenCalled();
  });
  expect(container.textContent).toBe("");
  serve({ run_status: null });
  const second = render(<RunProgress />);
  await vi.waitFor(() => {
    expect(getRunStatus).toHaveBeenCalledTimes(2);
  });
  expect(second.container.textContent).toBe("");
});
