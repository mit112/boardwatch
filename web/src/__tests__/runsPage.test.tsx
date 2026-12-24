import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

const RUN_VIEWS = "Run views";

function railButton(name: string): HTMLElement {
  return within(screen.getByRole("navigation", { name: RUN_VIEWS })).getByRole("button", { name });
}

function openView(name: string): void {
  fireEvent.click(railButton(name));
}

/** The page is ready once the verdict, which waits for the run list and the details, is drawn. */
async function verdictHeading(): Promise<HTMLElement> {
  return within(await screen.findByRole("region", { name: "Verdict" })).findByRole("heading", { level: 2 });
}

async function renderRuns(funnel: RunFunnel, runs: RunSummary[] = [runSummary()]): Promise<void> {
  vi.mocked(getRuns).mockResolvedValue({ runs });
  vi.mocked(getFunnel).mockResolvedValue(funnel);
  render(<RunsPage />);
  await screen.findByRole("button", { name: "Steps" });
}

/** The value beside a `<dt>`, which is how every metric pair on this page is built. */
function valueFor(scope: HTMLElement, label: string): string {
  return within(scope).getByText(label).nextElementSibling?.textContent ?? "";
}

function rowOf(runId: number): HTMLElement {
  const row = document.querySelector<HTMLElement>(`[data-row-id="${String(runId)}"]`);
  if (row === null) throw new Error(`no row for run ${String(runId)}`);
  return row;
}

it("prints the run's fatal reason, not just that it was fatal", async () => {
  await renderRuns(
    runFunnel({
      fatal: "cohort incomplete: 10 shortlisted candidates unaccounted: 4288, 20797, …",
      errors: ["no leads emitted"],
    }),
  );

  // The reason is the whole diagnostic; "this run ended fatally" above an empty list is not.
  expect(screen.getByText(/cohort incomplete: 10 shortlisted candidates unaccounted/)).toBeDefined();
  expect(screen.getByText("no leads emitted")).toBeDefined();
});

it("renders the review's numbers and says in words when batches were skipped", async () => {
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

  const band = screen.getByRole("region", { name: "Final review" });
  expect(valueFor(band, "Judged")).toBe("812");
  expect(valueFor(band, "Eligible")).toBe("466");
  expect(valueFor(band, "Ineligible")).toBe("291");
  expect(valueFor(band, "Uncertain")).toBe("55");
  expect(valueFor(band, "Batches skipped")).toBe("2");
  // The one number that changes what the reader does, so it is said in words as well as shown.
  expect(within(band).getByText(/2 batches were not reviewed/)).toBeDefined();
});

it("says a review nobody measured was not measured, and never prints it as zero", async () => {
  await renderRuns(runFunnel({ gate: null }));

  const band = screen.getByRole("region", { name: "Final review" });
  expect(band.textContent).toContain("Not measured");
  expect(band.textContent).not.toContain("0");
});

it("shows a step's wall clock beside its name", async () => {
  await renderRuns(
    runFunnel({
      stages: [funnelStage({ name: "eligibility" })],
      stage_durations: [
        { name: "eligibility", seconds: 12.345 },
        { name: "lanes", seconds: 390.2 },
      ],
    }),
  );
  openView("Steps");

  expect(screen.getByText("12.3 s")).toBeDefined();
});

it("says a step that reported nothing was not measured, and a step that does not add up says so", async () => {
  await renderRuns(
    runFunnel({
      stages: [
        funnelStage({ name: "delivery", instrumented: false, entered: null, advanced: null }),
        funnelStage({ name: "scan", reconciled: false }),
      ],
    }),
  );
  openView("Steps");

  const delivery = screen.getByRole("heading", { name: "Delivery" }).closest("li");
  expect(delivery?.textContent).toContain("Not measured");
  expect(delivery?.textContent).toContain("not the same as zero");
  expect(delivery?.textContent).not.toMatch(/0 entered/);
  expect(screen.getByRole("heading", { name: "Scan" }).closest("li")?.textContent).toContain(
    "Counts do not add up",
  );
});

it("writes a stage and a drop reason in plain words, with the raw name in the title", async () => {
  await renderRuns(
    runFunnel({
      stages: [funnelStage({ name: "scan", drops: [{ reason: "board_failed", count: 7, note: "" }] })],
    }),
  );
  openView("Steps");

  expect(screen.getByText("Board failed").getAttribute("title")).toBe("board_failed");
  expect(screen.getByRole("heading", { name: "Scan" }).getAttribute("title")).toBe("scan");
});

it("shows a step note's first sentence and collapses the rest", async () => {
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
  openView("Steps");

  const first = screen.getByText(/The stage D-016 exists for/);
  expect(first.closest("details")).toBeNull();
  // A backtick span is code, not a literal backtick in prose.
  expect(screen.getByText("hidden_below_cutoff").tagName).toBe("CODE");

  const details = screen.getByText(/It is the remainder of the others/).closest("details");
  expect(details).not.toBeNull();
  expect(details?.open).toBe(false);
});

it("links a run's jobs to that run's slice of the queue", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, leads: 8 })]);

  expect(screen.getByRole("link", { name: "8" }).getAttribute("href")).toBe("#/queue?run=5");
});

it.each([
  [19, "19 résumés"],
  [1, "1 résumé"],
])("counts an upkeep run's %i as résumés made, not jobs delivered", async (leads, words) => {
  vi.mocked(getRuns).mockResolvedValue({
    runs: [runSummary({ id: 5, kind: "maintenance", boards_attempted: 0, boards_failed: null, leads })],
  });
  vi.mocked(getFunnel).mockRejectedValue(notFound(5));
  render(<RunsPage />);
  const summary = await screen.findByRole("region", { name: "Run summary" });

  expect(rowOf(5).textContent).toContain(words);
  expect(rowOf(5).textContent).not.toMatch(/jobs?\b/);
  expect(valueFor(summary, "Résumés made")).toBe(String(leads));
  expect(within(summary).queryByText("Jobs delivered")).toBeNull();
  expect(within(summary).getByRole("link", { name: String(leads) }).getAttribute("href")).toBe("#/queue?run=5");
});

it("calls a run nothing has closed running, in the list and in the summary", async () => {
  await renderRuns(runFunnel(), [runSummary({ id: 5, finished: null, status: "running" })]);

  expect(within(rowOf(5)).getByText("Running")).toBeDefined();
  expect(valueFor(screen.getByRole("region", { name: "Run summary" }), "Status")).toBe("Running");
});

/*
 * Recovery. Run 529 was a résumé re-render: the store has a row for it and no funnel artifact, and
 * the page used to open on it and print "404 from /api/runs/529" as the whole page. These pin what
 * the reader gets instead: a real run, a plain sentence, and a way out; no status code is the
 * message.
 */
function notFound(runId: number): Error {
  return Object.assign(new Error(`404 from /api/runs/${String(runId)}`), { status: 404 });
}

function failing(runId: number): Error {
  return Object.assign(new Error(`503 from /api/runs/${String(runId)}`), { status: 503 });
}

const SKIPPED = /Showing run 528, the newest with details\. Run 529 has none\./;

describe("a run that has no stored funnel", () => {
  it("opens on the newest run that has one, and says which run it skipped", async () => {
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      id === 529 ? Promise.reject(notFound(529)) : Promise.resolve(runFunnel({ run_id: id })),
    );
    render(<RunsPage />);

    await screen.findByText(SKIPPED);
    await screen.findByRole("button", { name: "Steps" });
    // The list still holds the run it skipped: nothing was hidden.
    expect(rowOf(529)).toBeTruthy();
    expect(rowOf(528).getAttribute("aria-selected")).toBe("true");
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
    await screen.findByRole("button", { name: "Steps" });

    // The reader chooses the run with no details on purpose.
    fireEvent.click(rowOf(529));
    const notice = await screen.findByRole("alert");
    expect(within(notice).getByText("No details are stored for run 529.")).toBeTruthy();
    // Not a status code, and not a reason invented for the missing file.
    expect(notice.textContent).not.toMatch(/404|api\/runs/);
    expect(notice.textContent).not.toMatch(/because|probably|crashed/i);
    // The run's own summary is still on the page, so what is known is not taken away.
    expect(screen.getByRole("region", { name: "Run summary" })).toBeTruthy();

    fireEvent.click(within(notice).getByRole("button", { name: "Show the newest run that has details" }));
    await screen.findByRole("button", { name: "Steps" });
  });

  it("skips a file it cannot draw, instead of throwing, and says which run it skipped", async () => {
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

    await screen.findByText(SKIPPED);
    expect(screen.queryByText(/can't be drawn/)).toBeNull();
  });

  it("explains a picked run whose file is incomplete, and offers the way out", async () => {
    const thin = { run_id: 529, stages: [] } as unknown as RunFunnel;
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 529 }), runSummary({ id: 528 })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      Promise.resolve(id === 529 ? thin : runFunnel({ run_id: id })),
    );
    render(<RunsPage />);
    await screen.findByRole("button", { name: "Steps" });

    fireEvent.click(rowOf(529));
    const notice = await screen.findByRole("alert");
    expect(within(notice).getByText("The details for run 529 can't be drawn.")).toBeTruthy();
    expect(notice.textContent).toMatch(/missing parts this page needs/);
    expect(notice.textContent).not.toMatch(/404|TypeError|undefined/);
    expect(
      within(notice).getByRole("button", { name: "Show the newest run that has details" }),
    ).toBeTruthy();
  });

  it("offers a retry, in words, when the request itself failed", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 })] });
    vi.mocked(getFunnel).mockRejectedValueOnce(failing(7)).mockResolvedValue(runFunnel({ run_id: 7 }));
    render(<RunsPage />);

    const notice = await screen.findByRole("alert");
    within(notice).getByText(/This run['’]s details could not be loaded just now\./);
    expect(notice.textContent).not.toMatch(/503|api\/runs/);
    fireEvent.click(within(notice).getByRole("button", { name: "Try again" }));
    await screen.findByRole("button", { name: "Steps" });
  });

  it("does not walk the whole table when no run has a funnel", async () => {
    const runs = Array.from({ length: 40 }, (_, index) => runSummary({ id: 100 - index }));
    vi.mocked(getRuns).mockResolvedValue({ runs });
    // Counted from zero: the mock's call log is shared with every earlier test in this file.
    vi.mocked(getFunnel).mockClear();
    vi.mocked(getFunnel).mockImplementation((id: number) => Promise.reject(notFound(id)));
    render(<RunsPage />);

    // Up to twelve answers have to arrive first, so a busy machine gets longer than the default second.
    await screen.findByText(/^No details are stored for run /, {}, { timeout: 10_000 });
    // A bounded look-back: a store with none costs a handful of fast 404s, not forty.
    expect(vi.mocked(getFunnel).mock.calls.length).toBeLessThanOrEqual(12);
    // T500: 0.9 s on an idle Mac, 5.2 s in a gate beside a game, so the default 5 s limit cut it
    // off. 20 s leaves the 10 s wait above room to fail first, with its own message.
  }, 20_000);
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
    await screen.findByRole("button", { name: "Steps" });
  });

  it("says no runs are recorded, rather than loading forever, when the table is empty", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [] });
    render(<RunsPage />);
    await screen.findByText("No runs are recorded yet.");
  });
});

describe("the run summary", () => {
  it("names head-scanned boards only once a head scan has run (T340)", async () => {
    await renderRuns(runFunnel(), [runSummary({ id: 5, boards_head: 3 })]);
    expect(valueFor(screen.getByRole("region", { name: "Run summary" }), "Head-scanned boards")).toBe("3");
  });

  it("leaves the head cell out of a run with none", async () => {
    await renderRuns(runFunnel(), [runSummary({ id: 5, boards_head: 0 })]);
    expect(
      within(screen.getByRole("region", { name: "Run summary" })).queryByText("Head-scanned boards"),
    ).toBeNull();
  });

  it("leaves an unrecorded count out, says so once, and never prints it as 0", async () => {
    await renderRuns(runFunnel(), [
      runSummary({ boards_partial: null, new_count: null, boards_unchanged: null, leads: 8 }),
    ]);
    const summary = screen.getByRole("region", { name: "Run summary" });
    expect(within(summary).queryByText("Partial boards")).toBeNull();
    expect(within(summary).queryByText("New jobs")).toBeNull();
    expect(within(summary).getAllByText("3 counts were not recorded.")).toHaveLength(1);
    // The counts that were recorded still show, with their own values.
    expect(valueFor(summary, "Boards completed")).toBe("121 of 124");
    expect(valueFor(summary, "Failed boards")).toBe("3");
  });

  it("says nothing about missing counts when every count was recorded", async () => {
    await renderRuns(runFunnel(), [runSummary()]);
    expect(screen.getByRole("region", { name: "Run summary" }).textContent).not.toMatch(/not recorded/);
  });
});

describe("the page as a desk", () => {
  it("opens on the Overview with the verdict, and the other views are one click away", async () => {
    await renderRuns(runFunnel(), [runSummary({ boards_failed: 3 })]);

    expect(railButton("Overview").getAttribute("aria-current")).toBe("true");
    const verdict = screen.getByRole("region", { name: "Verdict" });
    expect(within(verdict).getByRole("heading", { name: "Worked, with gaps" })).toBeTruthy();
    expect(within(verdict).getByText(/3 of 124 boards failed/)).toBeTruthy();
    // Nothing of the other views is drawn.
    expect(screen.queryByRole("region", { name: "Steps" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Boards" })).toBeNull();
    for (const name of ["Steps", "Boards", "Review", "Sources", "Trends", "Store"]) {
      expect(railButton(name)).toBeTruthy();
    }
  });

  it("opens the matching view from a to-do", async () => {
    await renderRuns(runFunnel(), [runSummary({ boards_failed: 3 })]);
    const verdict = screen.getByRole("region", { name: "Verdict" });

    fireEvent.click(within(verdict).getByRole("button", { name: "Check the boards that failed." }));

    expect(screen.getByRole("region", { name: "Boards" })).toBeTruthy();
    expect(railButton("Boards").getAttribute("aria-current")).toBe("true");
    // Focus lands on the record, not on <body>, because the link it came from is gone.
    expect(document.activeElement).toBe(screen.getByRole("region", { name: "Selected run" }));
  });

  it("opens Review from the skipped-batches to-do and Steps from the add-up to-do", async () => {
    const gate = runFunnel().gate;
    if (gate === null) throw new Error("fixture has a gate");
    await renderRuns(runFunnel({ gate: { ...gate, failed_open_batches: 1 }, reconciles: false }), [
      runSummary({ boards_failed: 0 }),
    ]);
    const verdict = screen.getByRole("region", { name: "Verdict" });
    fireEvent.click(within(verdict).getByRole("button", { name: "See the steps that do not add up." }));
    expect(railButton("Steps").getAttribute("aria-current")).toBe("true");
    openView("Overview");
    fireEvent.click(
      within(screen.getByRole("region", { name: "Verdict" })).getByRole("button", {
        name: "See what was not reviewed.",
      }),
    );
    expect(railButton("Review").getAttribute("aria-current")).toBe("true");
  });

  it("says Nothing to do when a run worked", async () => {
    await renderRuns(runFunnel({ scan: { ...runFunnel().scan, boards_failed: 0 } }), [
      runSummary({ boards_failed: 0, finished: new Date().toISOString() }),
    ]);
    const verdict = screen.getByRole("region", { name: "Verdict" });
    expect(within(verdict).getByRole("heading", { name: "Worked" })).toBeTruthy();
    expect(within(verdict).getByText("Nothing to do.")).toBeTruthy();
  });

  it("reads a run with no stored details as Not known, and leaves out the views that need them", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 9 })] });
    vi.mocked(getFunnel).mockRejectedValue(notFound(9));
    render(<RunsPage />);
    await screen.findByText("No details are stored for run 9.");
    expect(
      within(screen.getByRole("region", { name: "Verdict" })).getByRole("heading", { name: "Not known" }),
    ).toBeTruthy();
    const rail = within(screen.getByRole("navigation", { name: RUN_VIEWS }));
    expect(rail.queryByRole("button", { name: "Boards" })).toBeNull();
    expect(rail.queryByRole("button", { name: "Steps" })).toBeNull();
    expect(rail.getByRole("button", { name: "Trends" })).toBeTruthy();
  });

  it("falls back to Overview, and says Not known, when the chosen run has no details", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 }), runSummary({ id: 6 })] });
    vi.mocked(getFunnel).mockImplementation((id: number) =>
      id === 7 ? Promise.resolve(runFunnel({ run_id: 7 })) : Promise.reject(notFound(id)),
    );
    render(<RunsPage />);
    await screen.findByRole("button", { name: "Boards" });
    openView("Boards");
    expect(screen.getByRole("region", { name: "Boards" })).toBeTruthy();

    fireEvent.click(rowOf(6));

    await screen.findByText("No details are stored for run 6.");
    expect(screen.queryByRole("region", { name: "Boards" })).toBeNull();
    expect(railButton("Overview").getAttribute("aria-current")).toBe("true");
    expect(
      within(screen.getByRole("region", { name: "Verdict" })).getByRole("heading", { name: "Not known" }),
    ).toBeTruthy();
  });

  it("keeps the current view when the chosen run has it", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 }), runSummary({ id: 6 })] });
    vi.mocked(getFunnel).mockImplementation((id: number) => Promise.resolve(runFunnel({ run_id: id })));
    render(<RunsPage />);
    await screen.findByRole("button", { name: "Boards" });
    openView("Boards");

    fireEvent.click(rowOf(6));

    await waitFor(() => {
      expect(vi.mocked(getFunnel)).toHaveBeenLastCalledWith(6);
    });
    expect(railButton("Boards").getAttribute("aria-current")).toBe("true");
    expect(screen.getByRole("region", { name: "Boards" })).toBeTruthy();
  });

  it("tells several runs of one day apart, and says nothing for a run that worked", async () => {
    await renderRuns(runFunnel({ scan: { ...runFunnel().scan, boards_failed: 0 } }), [
      runSummary({
        id: 8,
        started: "2026-12-15T18:33:00",
        finished: "2026-12-15T19:03:00",
        boards_failed: 0,
        leads: 59,
      }),
      runSummary({
        id: 7,
        started: "2026-12-15T04:00:00",
        finished: "2026-12-15T04:10:00",
        boards_failed: 2,
        leads: null,
      }),
      runSummary({ id: 6, started: "2026-12-14T04:00:00", finished: null, status: "running" }),
    ]);

    const first = rowOf(8).textContent;
    expect(first).toContain("Tue, Dec 15");
    expect(first).toContain("07:03 PM · 30 min");
    expect(first).toContain("59 jobs");
    // Worked: no fact at all.
    expect(first).not.toMatch(/Worked|Failed|Running|Not known/);
    const second = rowOf(7).textContent;
    expect(second).toContain("04:10 AM · 10 min");
    expect(second).toContain("Worked with gaps");
    // Jobs delivered not recorded: no number, and never "0 jobs".
    expect(second).not.toMatch(/jobs/);
    const third = rowOf(6).textContent;
    expect(third).toContain("Mon, Dec 14");
    expect(third).toContain("Started 04:00 AM");
    expect(third).toContain("Running");
  });

  it("keeps many notes closed, shows a few, and gives no missing-details notice for a scan", async () => {
    const many = Array.from({ length: 144 }, (_, at) => `note ${String(at)}`);
    await renderRuns(runFunnel({ errors: many }));
    expect(screen.getByText("144 notes from the run").closest("details")?.open).toBe(false);
    cleanup();
    await renderRuns(runFunnel({ errors: many.slice(0, 2) }));
    expect(screen.getByText("2 notes from the run").closest("details")?.open).toBe(true);
    cleanup();

    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 9, kind: "scan", incremental: true })] });
    vi.mocked(getFunnel).mockRejectedValue(notFound(9));
    render(<RunsPage />);
    const verdict = await screen.findByRole("region", { name: "Verdict" });
    await within(verdict).findByText(/Run 9 finished/);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("opens on the night when an upkeep run came after it, and can still say it did not run", async () => {
    vi.mocked(getRuns).mockResolvedValue({
      runs: [runSummary({ id: 208, kind: "maintenance" }), runSummary({ id: 207, kind: "delivery" }), runSummary({ id: 206, kind: "delivery" })],
    });
    vi.mocked(getFunnel).mockImplementation((id: number) => (id === 208 ? Promise.reject(notFound(208)) : Promise.resolve(runFunnel({ run_id: id }))));
    render(<RunsPage />);
    const verdict = await screen.findByRole("region", { name: "Verdict" });
    // The fixture's nights are months old, and only the newest night may be called "Did not run".
    await within(verdict).findByText("Did not run");
    expect(rowOf(207).getAttribute("aria-selected")).toBe("true");
    expect(screen.queryByText(/has none/)).toBeNull();
    expect(vi.mocked(getFunnel)).not.toHaveBeenCalledWith(208);
  });

  it("selects a run from the list", async () => {
    vi.mocked(getRuns).mockResolvedValue({ runs: [runSummary({ id: 7 }), runSummary({ id: 6 })] });
    vi.mocked(getFunnel).mockImplementation((id: number) => Promise.resolve(runFunnel({ run_id: id })));
    render(<RunsPage />);
    await screen.findByRole("button", { name: "Steps" });
    expect(rowOf(7).getAttribute("aria-selected")).toBe("true");
    fireEvent.click(rowOf(6));
    expect(rowOf(6).getAttribute("aria-selected")).toBe("true");
    await waitFor(() => {
      expect(vi.mocked(getFunnel)).toHaveBeenLastCalledWith(6);
    });
  });
});

describe("the boards table", () => {
  const boards = Array.from({ length: 120 }, (_, index) => {
    const n = String(index + 1).padStart(3, "0");
    return {
      provider: index % 2 === 0 ? "greenhouse" : "lever",
      board_slug: `board-${n}`,
      company_source: "careers",
      open_postings: 10 + index,
      unique: null,
      assisted: index,
      eligible: index,
      leads: 1,
      applied: 0,
    };
  });

  function bodyRows(): HTMLElement[] {
    const table = within(screen.getByRole("region", { name: "Boards" })).getByRole("table");
    return within(table).getAllByRole("row").slice(1);
  }

  it("draws at most 50 rows at a time, and its filter searches all 120", async () => {
    await renderRuns(runFunnel({ sources: boards }));
    openView("Boards");

    const panel = within(screen.getByRole("region", { name: "Boards" }));
    expect(bodyRows()).toHaveLength(50);
    expect(panel.getByText("1–50 of 120")).toBeTruthy();
    fireEvent.click(panel.getByRole("button", { name: "Next" }));
    expect(panel.getByText("51–100 of 120")).toBeTruthy();
    fireEvent.click(panel.getByRole("button", { name: "Next" }));
    expect(bodyRows()).toHaveLength(20);

    // A board that is on the third page is found without turning to it.
    fireEvent.change(panel.getByRole("searchbox", { name: "Filter boards" }), {
      target: { value: "board-117" },
    });
    expect(bodyRows()).toHaveLength(1);
    expect(bodyRows()[0]?.textContent).toContain("board-117");
    expect(panel.getByText("1–1 of 1")).toBeTruthy();
  });

  it("leaves out a column that says the same on every board, and keeps one that varies", async () => {
    await renderRuns(runFunnel({ sources: boards }));
    openView("Boards");

    const heads = within(screen.getByRole("region", { name: "Boards" }))
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent);
    // Source ("careers") and Unique (never recorded) are the same on all 120.
    expect(heads).not.toContain("Source");
    expect(heads).not.toContain("Unique");
    expect(heads).toContain("Provider");
    expect(heads).toContain("Board");
  });
});

describe("a run whose failed-board count is not recorded", () => {
  const notKnown = (): RunFunnel => runFunnel({ scan: { ...runFunnel().scan, boards_failed: null } });

  it("never reads as a clean Worked when neither the row nor the details know", async () => {
    await renderRuns(notKnown(), [runSummary({ boards_failed: null, finished: new Date().toISOString() })]);
    const heading = await verdictHeading();
    expect(heading.textContent).toBe("Not known");
    expect(screen.queryByRole("heading", { name: "Worked" })).toBeNull();
    expect(screen.getByRole("region", { name: "Verdict" }).textContent).toMatch(
      /how many boards failed was not recorded/,
    );
  });

  it("reads as Worked when the details know it was none", async () => {
    await renderRuns(runFunnel({ scan: { ...runFunnel().scan, boards_failed: 0 } }), [
      runSummary({ boards_failed: null, finished: new Date().toISOString() }),
    ]);
    expect((await verdictHeading()).textContent).toBe("Worked");
  });
});
