import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { RunFunnel, RunSummary } from "../api/types";
import { funnelStage, runFunnel, runSummary } from "../test/rows";

/*
 * The runs page against its own artifact. Every finding here is the same shape: the funnel
 * carries the answer and the page did not print it, so each test names a value that exists in
 * `reports/run_funnel.funnel_to_dict` and asserts the reader can see it.
 *
 * The client is mocked rather than the fixture server driven, because `src/fixtures/` may only be
 * reached through the dynamic import in `api/client.ts` and no test may import it.
 */
vi.mock("../api/client", () => ({
  getRuns: vi.fn(),
  getFunnel: vi.fn(),
  getRunTrends: vi.fn(),
}));

// Imported AFTER the mock factory, which vitest hoists above both.
import { getFunnel, getRunTrends, getRuns } from "../api/client";
import { RunsPage } from "../routes/RunsPage";

// The trend strip is its own request and has its own suite; this one is about the funnel, so it
// gets a history with nothing in it, which renders nothing.
beforeEach(() => {
  vi.mocked(getRunTrends).mockResolvedValue({ stage_names: [], runs: [] });
});

/**
 * Every drill-down is a closed question that mounts its panels only when opened, so a test about
 * what is inside one opens them all first. Waits for the funnel, which is what makes the funnel's
 * questions appear.
 */
async function showFunnel(): Promise<void> {
  await screen.findByRole("button", { name: "What happened to the jobs, step by step?" });
  const questions = screen.getByRole("region", { name: "Questions" });
  for (const button of within(questions).getAllByRole("button")) {
    if (button.getAttribute("aria-expanded") === "false") fireEvent.click(button);
  }
  await screen.findByRole("heading", { name: "Run funnel" });
}

async function renderRuns(funnel: RunFunnel, runs: RunSummary[] = [runSummary()]): Promise<void> {
  vi.mocked(getRuns).mockResolvedValue({ runs });
  vi.mocked(getFunnel).mockResolvedValue(funnel);
  render(<RunsPage />);
  // The funnel section only exists once both requests have settled.
  await showFunnel();
}

function gateBand(): HTMLElement {
  return screen.getByRole("region", { name: "Final eligibility gate" });
}

/** The value beside a `<dt>`, which is how every metric pair on this page is built. */
function valueFor(scope: HTMLElement, label: string): string {
  return within(scope).getByText(label).nextElementSibling?.textContent ?? "";
}

it("prints the run's fatal reason, not just that it was fatal", async () => {
  await renderRuns(
    runFunnel({
      fatal: "cohort incomplete: 10 shortlisted candidates unaccounted: 4288, 20797, …",
      errors: ["no leads emitted"],
    }),
  );

  // The reason is the whole diagnostic; "this run ended fatally" above an empty list is not.
  expect(
    screen.getByText(/cohort incomplete: 10 shortlisted candidates unaccounted/),
  ).toBeDefined();
  expect(screen.getByText("no leads emitted")).toBeDefined();
});

it("renders the gate's five numbers and says in words when batches failed open", async () => {
  await renderRuns(
    runFunnel({
      gate: {
        instrumented: true,
        judged: 812,
        eligible: 466,
        ineligible: 291,
        uncertain: 55,
        failed_open_batches: 2,
      },
    }),
  );

  const band = gateBand();
  expect(valueFor(band, "judged")).toBe("812");
  expect(valueFor(band, "eligible")).toBe("466");
  expect(valueFor(band, "ineligible")).toBe("291");
  expect(valueFor(band, "uncertain")).toBe("55");
  expect(valueFor(band, "failed open")).toBe("2");
  // The one number that changes what the reader does, so it is said in words as well as weighted:
  // colour alone would carry the whole signal.
  expect(within(band).getByText(/2 batches failed open/)).toBeDefined();
});

it("says a missing gate was not instrumented, and never prints it as zero", async () => {
  await renderRuns(runFunnel({ gate: null }));

  const band = gateBand();
  expect(band.textContent).toContain("not instrumented");
  // `gate_to_dict` emits nulls, never zeros, for exactly this reason: nobody took the measurement.
  expect(band.textContent).not.toContain("0");
});

it("shows a stage's wall clock beside its name", async () => {
  await renderRuns(
    runFunnel({
      stages: [funnelStage({ name: "eligibility" })],
      stage_durations: [
        { name: "eligibility", seconds: 12.345 },
        { name: "lanes", seconds: 390.2 },
      ],
    }),
  );

  expect(screen.getByText("12.3 s")).toBeDefined();
});

it("shows a stage note's first sentence and collapses the rest", async () => {
  await renderRuns(
    runFunnel({
      stages: [
        funnelStage({
          name: "shortlist",
          note:
            "The stage D-016 exists for: the `hidden_below_cutoff` bucket. It is the remainder " +
            "of the others, so the stage balances by construction.",
        }),
      ],
    }),
  );

  const first = screen.getByText(/The stage D-016 exists for/);
  expect(first.closest("details")).toBeNull();
  // A backtick span is code, not a literal backtick in prose.
  expect(screen.getByText("hidden_below_cutoff").tagName).toBe("CODE");

  const rest = screen.getByText(/It is the remainder of the others/);
  const details = rest.closest("details");
  expect(details).not.toBeNull();
  expect(details?.open).toBe(false);
});

it("links a run's leads to that run's slice of the queue", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, leads: 8 })]);

  const link = screen.getByRole("link", { name: "8" });
  expect(link.getAttribute("href")).toBe("#/queue?run=5");
});

it("calls a run nothing has closed running, in the picker and in the summary", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, finished: null, status: "running" })]);

  expect(screen.getByRole("option", { name: /5 · started .* · running/ })).toBeDefined();
  expect(valueFor(screen.getByRole("region", { name: "Run summary" }), "status")).toBe("running");
});

/*
 * Recovery. Run 529 was a résumé re-render: the store has a row for it and no funnel artifact, and
 * the page used to open on it and print "404 from /api/runs/529" as the whole page. These pin what
 * the reader gets instead — a real run, a plain sentence, and a way out — and that no status code
 * is the message.
 */
function notFound(runId: number): Error {
  return Object.assign(new Error(`404 from /api/runs/${String(runId)}`), { status: 404 });
}

function failing(runId: number): Error {
  return Object.assign(new Error(`503 from /api/runs/${String(runId)}`), { status: 503 });
}

describe("a run that has no stored funnel", () => {
  it("opens on the newest run that has one, and says which run it skipped", async () => {
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      id === 529 ? Promise.reject(notFound(529)) : Promise.resolve(runFunnel({ run_id: id })),
    );
    render(<RunsPage />);

    await showFunnel();
    screen.getByText(/Showing run 528 — the newest run with a stored funnel\. Run 529 is listed but has none\./);
    // The picker still lists the run it skipped: nothing was hidden.
    expect(screen.getByRole("option", { name: /^529 ·/ })).toBeTruthy();
    expect(screen.queryByText(/404/)).toBeNull();
  });

  it("explains a run the reader picked, in words, and offers the way out", async () => {
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      id === 529 ? Promise.reject(notFound(529)) : Promise.resolve(runFunnel({ run_id: id })),
    );
    render(<RunsPage />);
    await showFunnel();

    // The reader chooses the run with no funnel on purpose.
    fireEvent.change(screen.getByRole("combobox", { name: "Run" }), { target: { value: "529" } });
    const notice = await screen.findByRole("alert");
    expect(within(notice).getByText("No funnel is stored for run 529.")).toBeTruthy();
    // Not a status code, and not a reason invented for the missing file.
    expect(notice.textContent).not.toMatch(/404|api\/runs/);
    expect(notice.textContent).not.toMatch(/because|probably|crashed/i);
    // The run's own summary is still on the page, so what is known is not taken away.
    expect(screen.getByRole("region", { name: "Run summary" })).toBeTruthy();

    fireEvent.click(within(notice).getByRole("button", { name: "Show the newest run that has one" }));
    await showFunnel();
  });

  it("skips a funnel file it cannot draw, instead of throwing, and says which run it skipped", async () => {
    // A file from an older writer, or a cut-off one: it comes back 200 but lacks `errors`,
    // `sources`, `lanes` and `coverage`. The server passes stored files through unchanged.
    const thin = { run_id: 529, stages: [], reconciles: true } as unknown as RunFunnel;
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      Promise.resolve(id === 529 ? thin : runFunnel({ run_id: id })),
    );
    render(<RunsPage />);

    await showFunnel();
    screen.getByText(/Showing run 528 — the newest run with a stored funnel\. Run 529 is listed but has none\./);
    expect(screen.queryByText(/could not be drawn/)).toBeNull();
  });

  it("explains a picked run whose funnel file is incomplete, and offers the way out", async () => {
    const thin = { run_id: 529, stages: [] } as unknown as RunFunnel;
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      Promise.resolve(id === 529 ? thin : runFunnel({ run_id: id })),
    );
    render(<RunsPage />);
    await showFunnel();

    fireEvent.change(screen.getByRole("combobox", { name: "Run" }), { target: { value: "529" } });
    const notice = await screen.findByRole("alert");
    expect(within(notice).getByText("The funnel for run 529 can't be drawn.")).toBeTruthy();
    expect(notice.textContent).toMatch(/missing parts this page needs/);
    expect(notice.textContent).not.toMatch(/404|TypeError|undefined/);
    expect(within(notice).getByRole("button", { name: "Show the newest run that has one" })).toBeTruthy();
  });

  it("offers a retry, in words, when the request itself failed", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 })] });
    vi.mocked(getFunnel).mockRejectedValueOnce(failing(7)).mockResolvedValue(runFunnel({ run_id: 7 }));
    render(<RunsPage />);

    const notice = await screen.findByRole("alert");
    within(notice).getByText(/This run['’]s details could not be loaded just now\./);
    expect(notice.textContent).not.toMatch(/503|api\/runs/);
    fireEvent.click(within(notice).getByRole("button", { name: "Try again" }));
    await showFunnel();
  });

  it("does not walk the whole table when no run has a funnel", async () => {
    const runs = Array.from({ length: 40 }, (_, index) => runSummary({ id: 100 - index }));
    vi.mocked(getRuns).mockResolvedValue({ runs });
    // Counted from zero: the mock's call log is shared with every earlier test in this file.
    vi.mocked(getFunnel).mockClear();
    vi.mocked(getFunnel).mockImplementation((id: number) => Promise.reject(notFound(id)));
    render(<RunsPage />);

    await screen.findByText(/^No funnel is stored for run /);
    // A bounded look-back: a store with none costs a handful of fast 404s, not forty.
    expect(vi.mocked(getFunnel).mock.calls.length).toBeLessThanOrEqual(12);
  });
});

describe("a run list that cannot be loaded", () => {
  it("says so plainly and retries on request", async () => {
    vi.mocked(getRuns)
      .mockRejectedValueOnce(new Error("503 from /api/runs"))
      .mockResolvedValue({ runs: [runSummary({ id: 3 })] });
    vi.mocked(getFunnel).mockResolvedValue(runFunnel({ run_id: 3 }));
    render(<RunsPage />);

    const notice = await screen.findByRole("alert");
    within(notice).getByText("The run list could not be loaded.");
    expect(notice.textContent).not.toMatch(/503|api\/runs/);
    fireEvent.click(within(notice).getByRole("button", { name: "Try again" }));
    await showFunnel();
  });

  it("says no runs are recorded, rather than loading forever, when the table is empty", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [] });
    render(<RunsPage />);
    await screen.findByText("No runs are recorded yet.");
  });
});

it("names head-scanned boards in the summary only once a head scan has run (T340)", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, boards_head: 3 })]);
  expect(valueFor(screen.getByRole("region", { name: "Run summary" }), "Head-scanned boards")).toBe(
    "3",
  );
});

it("leaves the head cell out of a run with none", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, boards_head: 0 })]);
  expect(
    within(screen.getByRole("region", { name: "Run summary" })).queryByText("Head-scanned boards"),
  ).toBeNull();
});

describe("the calm page", () => {
  async function renderClosed(funnel: RunFunnel, runs: RunSummary[]): Promise<void> {
    vi.mocked(getRuns).mockResolvedValue({ runs });
    vi.mocked(getFunnel).mockResolvedValue(funnel);
    render(<RunsPage />);
    await screen.findByRole("button", { name: "What happened to the jobs, step by step?" });
  }

  it("opens on a verdict that is not plain Worked when boards failed, and on a to-do that opens the evidence", async () => {
    await renderClosed(runFunnel(), [runSummary({ boards_failed: 3 })]);
    const verdict = screen.getByRole("region", { name: "Verdict" });
    expect(within(verdict).getByRole("heading", { name: "Worked, with gaps" })).toBeTruthy();
    expect(within(verdict).getByText(/3 of 124 boards failed/)).toBeTruthy();
    // Every drill-down is closed and mounts nothing.
    expect(screen.queryByRole("region", { name: "Final eligibility gate" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Run funnel" })).toBeNull();

    fireEvent.click(within(verdict).getByRole("button", { name: "Check the boards that failed." }));
    expect(screen.getByRole("region", { name: "Boards" })).toBeTruthy();
  });

  it("says Nothing to do when a run worked", async () => {
    await renderClosed(
      runFunnel({ scan: { ...runFunnel().scan, boards_failed: 0 } }),
      [runSummary({ boards_failed: 0, finished: new Date().toISOString() })],
    );
    const verdict = screen.getByRole("region", { name: "Verdict" });
    expect(within(verdict).getByRole("heading", { name: "Worked" })).toBeTruthy();
    expect(within(verdict).getByText("Nothing to do.")).toBeTruthy();
  });

  it("reads a run with no stored funnel as Unknown", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 9 })] });
    vi.mocked(getFunnel).mockRejectedValue(notFound(9));
    render(<RunsPage />);
    await screen.findByText("No funnel is stored for run 9.");
    expect(
      within(screen.getByRole("region", { name: "Verdict" })).getByRole("heading", { name: "Unknown" }),
    ).toBeTruthy();
  });

  it("prints an unrecorded count as not recorded, never as 0", async () => {
    await renderClosed(runFunnel(), [runSummary({ boards_partial: null, new_count: null })]);
    fireEvent.click(screen.getByRole("button", { name: "What did this run count?" }));
    const summary = screen.getByRole("region", { name: "Run summary" });
    expect(valueFor(summary, "Partial boards")).toBe("not recorded");
    expect(valueFor(summary, "New postings")).toBe("not recorded");
  });

  it("selects a run from the strip of nights", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 }), runSummary({ id: 6 })] });
    vi.mocked(getFunnel).mockImplementation((id: number) => Promise.resolve(runFunnel({ run_id: id })));
    render(<RunsPage />);
    await screen.findByRole("button", { name: "What happened to the jobs, step by step?" });
    const nights = screen.getByRole("region", { name: "Last nights" });
    const buttons = within(nights).getAllByRole("button");
    expect(buttons[0]?.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(buttons[1] as HTMLElement);
    expect(vi.mocked(getFunnel)).toHaveBeenLastCalledWith(6);
  });
});
