import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AppliedHistoryResponse } from "../api/types";
import { appliedResponse, appliedRow, withoutFields } from "../test/rows";

/*
 * The applied history page (`#/applied`), which is the third route and the only read-only one.
 *
 * A lead leaves the queue the instant it is marked applied, so what this page is for is the state
 * that had no surface at all: what was applied to, when, whether the requisition is still up, and
 * which résumé went out. Each test below names one of those and asserts a reader can see it.
 *
 * The client is mocked rather than the fixture server driven, for the reason `runsPage.test.tsx`
 * gives: `src/fixtures/` may only be reached through the dynamic import in `api/client.ts`, and no
 * test may import it.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(),
  getDetail: vi.fn(),
  getAnswers: vi.fn(),
  getRuns: vi.fn(),
  getFunnel: vi.fn(),
  getApplied: vi.fn(),
  setApplicationStatus: vi.fn(),
  addApplicationNote: vi.fn(),
  getApplicationEvents: vi.fn(),
  getApplicationSent: vi.fn(),
  markApplied: vi.fn(),
  reapply: vi.fn(),
  markSkipped: vi.fn(),
  unskip: vi.fn(),
  unapply: vi.fn(),
  setJobFollowUp: vi.fn(),
  clearJobFollowUp: vi.fn(),
  report: vi.fn(),
  unreport: vi.fn(),
  revealFolder: vi.fn(),
  openPdf: vi.fn(),
}));

// Imported AFTER the mock factory, which vitest hoists above both.
import {
  addApplicationNote,
  clearJobFollowUp,
  getApplicationEvents,
  getApplied,
  getQueue,
  markApplied,
  reapply,
  setApplicationStatus,
  setJobFollowUp,
  unapply,
} from "../api/client";
import { App } from "../App";

/** The application rows: list items of the two lists (the "Needs you now" frame and the rest),
 *  in page order. */
function dataRows(): HTMLElement[] {
  return Array.from(
    document.querySelectorAll<HTMLElement>(
      'section[aria-label="Needs you now"] li, section[aria-label="Application history"] li',
    ),
  );
}

/** The value beside a `<dt>` in the counts, which is how every cell on them is built. They sit in
 *  the closed "Numbers" panel, so it is opened first. */
function bandValue(label: string): string {
  if (screen.queryByRole("region", { name: "Application counts" }) === null) {
    fireEvent.click(screen.getByRole("button", { name: "Numbers" }));
  }
  const band = screen.getByRole("region", { name: "Application counts" });
  return within(band).getByText(label).nextElementSibling?.textContent ?? "";
}

/** A row is one button; it opens the record on the right, where every control lives. */
function openRow(index = 0): void {
  fireEvent.click(within(dataRows()[index] as HTMLElement).getByRole("button"));
}

/** Draws the page. With exactly one application its record is opened, unless a test is about the
 *  list at rest; with several, a test opens the one it is about with `openRow`. */
async function renderApplied(
  response: AppliedHistoryResponse,
  options: { open?: boolean } = {},
): Promise<void> {
  vi.mocked(getApplied).mockResolvedValue(response);
  render(<App />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  if (options.open !== false && response.rows.length === 1) openRow();
}

beforeEach(() => {
  vi.useFakeTimers();
  window.sessionStorage.clear();
  // The route is the URL, so the page under test is reached the way a bookmark reaches it.
  window.history.replaceState(null, "", "/#/applied");
  vi.mocked(getQueue).mockResolvedValue({
    rows: [],
    review: [],
    counts: {
      in_queue: 0,
      eligible: 0,
      uncertain: 0,
      judge_eligible: 0,
      judge_uncertain: 0,
      judge_unjudged: 0,
      ineligible: 0,
      review: 0,
      closed: 0,
      lane_copy: 0,
      applied_ever: 0,
      skipped: 0,
      reported: 0,
      delivered_last_run: 0,
      last_run_finished: null,
    },
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("the applied route", () => {
  it("draws the page at #/applied, beside the two tabs it did not replace", async () => {
    await renderApplied(appliedResponse([appliedRow({ company: "Acme Corp" })]));

    // The page, reached from the hash alone: no click, so this is the bookmark/reload path.
    expect(screen.getByRole("region", { name: "Application history" })).toBeTruthy();
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    // The third tab is pressed and the other two are still there — the route was ADDED.
    expect(screen.getByRole("button", { name: "Applied" }).getAttribute("aria-current")).toBe(
      "page",
    );
    expect(screen.getByRole("button", { name: "Jobs" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Runs" })).toBeTruthy();
  });

  it("contains a throw from the page in the route's own boundary, keeping the tabs", async () => {
    /*
     * D-363's containment at the route scope, for the new view. The throw is produced by real
     * component code meeting real data, never by a rigged component: a server NEWER than this
     * bundle is structural (`boardwatch web` serves the bundle from DISK and answers from the
     * Python it imported at STARTUP), and a field whose TYPE moved is the half no `== null` guard
     * can reach — `rows` arriving as an object makes `.filter` throw during render.
     */
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    await renderApplied({
      rows: {} as unknown as AppliedHistoryResponse["rows"],
      counts: { total: 0, by_status: {}, posting_closed: 0, follow_up_due: 0 },
    });

    expect(screen.getByText("This view could not be drawn.")).toBeTruthy();
    // The nav sits OUTSIDE the boundary, so the other two views are one click away — which is the
    // only way out this card offers. Asserted as a pair: a test that looked for the card alone
    // would pass just as happily against a blank document with one card in it.
    expect(screen.getByRole("button", { name: "Jobs" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Runs" })).toBeTruthy();
  });
});

describe("the counts band", () => {
  it("shows the total, the closed-posting count and every status bucket", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow(),
        appliedRow({ posting_status: "closed", closed_at: "2026-09-12T09:00:00+00:00" }),
        appliedRow({ status: "withdrawn" }),
      ]),
    );

    expect(bandValue("applications")).toBe("3");
    // Applied AND since closed. The withdrawn row is on an open posting, so it is not in here
    // either way; the point is that the cell is its own figure and not folded into the total.
    expect(bandValue("posting closed")).toBe("1");
    expect(bandValue("applied")).toBe("2");
    expect(bandValue("withdrawn")).toBe("1");
    // A measured zero, printed. The catalog arrives whole, so "0 offers" is a reading rather
    // than a bucket the reader has to guess was absent.
    expect(bandValue("offer")).toBe("0");
  });

  it("carries the year on the applied date, and no time of day on the close", async () => {
    /*
     * This is the one page built to hold a MULTI-YEAR history, and it is sorted by this column by
     * default — so `Sep 10` alone printed the same label for 2025-09-10 and 2026-09-10 and the
     * list read as mis-sorted. `closed_at` is a DATE (the day the requisition went down), so a
     * time of day on it is precision the column does not have.
     */
    await renderApplied(
      appliedResponse([
        appliedRow({
          submitted_at: "2025-09-10T15:30:00+00:00",
          created_at: "2025-09-10T15:30:00+00:00",
          posting_status: "closed",
          closed_at: "2026-09-12T09:00:00+00:00",
        }),
      ]),
    );

    expect((dataRows()[0] as HTMLElement).textContent ?? "").toMatch(/2025/);
    const closed = screen.getByText(/^closed /).textContent ?? "";
    expect(closed).toMatch(/2026/);
    // No clock on a date. Written as "not a time" rather than as an exact string so the
    // assertion holds under whatever locale the reader's machine prints.
    expect(closed).not.toMatch(/\d:\d\d/);
  });

  it("says in words, and with a date, that a posting has closed", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ posting_status: "closed", closed_at: "2026-09-12T09:00:00+00:00" }),
      ]),
    );

    // SC 1.4.1: the reader has to be able to tell a dead requisition from a live one in a
    // screenshot and read aloud, so the marker is TEXT carrying the date, never a colour.
    expect(screen.getByText(/^closed /)).toBeTruthy();
  });
});

describe("the row's controls", () => {
  it("calls unapply and offers an undo that records it again", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(unapply).mockResolvedValue({ outcome: "transitioned", job_id: row.job_id });
    vi.mocked(reapply).mockResolvedValue({ outcome: "transitioned", job_id: row.job_id });

    fireEvent.click(screen.getByRole("button", { name: "Undo this record" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // The EXISTING inverse route, keyed on the posting the queue delivered — not a new write path.
    expect(vi.mocked(unapply)).toHaveBeenCalledWith(row.posting_id);
    const toast = screen.getByText(/^Undid the record for Acme Corp — Backend Engineer/);
    // It says what the status IS now, so "undone" cannot be read as "deleted".
    expect(toast.textContent ?? "").toMatch(/status is now withdrawn/);
    expect(toast.textContent ?? "").toMatch(/Undo records it again/);

    // And the undo is real, and puts the SAME submission back (its date kept, group D follow-up
    // 12) rather than recording a new one through the forward route.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(vi.mocked(reapply)).toHaveBeenCalledWith(row.posting_id);
    expect(vi.mocked(markApplied)).not.toHaveBeenCalled();
  });

  it("does not claim a withdrawal the server says it did not make", async () => {
    // `mark_job_unapplied` answers `unchanged` for an attempt that does not read as applied.
    const row = appliedRow({ company: "Acme Corp", status: "interested" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(unapply).mockResolvedValue({ outcome: "unchanged", job_id: row.job_id });

    fireEvent.click(screen.getByRole("button", { name: "Undo this record" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(screen.getByText(/Nothing to undo for Acme Corp/)).toBeTruthy();
    // No undo is offered, because nothing was done to undo.
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("offers neither control on a row whose job never reached the queue", async () => {
    // The imported-history shape: no delivered posting, so there is no id to open a PDF with and
    // none to unmark. Said in words rather than left as two buttons that are simply missing.
    await renderApplied(
      appliedResponse([appliedRow({ posting_id: null, pdf_available: false })]),
    );

    expect(screen.queryByRole("button", { name: "Undo this record" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open PDF" })).toBeNull();
    expect(screen.getByText(/never delivered/)).toBeTruthy();
  });
});

  it("links the title at the board's apply page, in a new tab", async () => {
    /*
     * `apply_url` was on the wire and rendered nowhere, so an applied row offered no way back to
     * the posting — the thing a reader on a recruiter call reaches for. The title carries it: it
     * already names the lead, so the link needs no second label.
     */
    await renderApplied(
      appliedResponse([
        appliedRow({ title: "Backend Engineer", apply_url: "https://careers.acme.test/apply" }),
      ]),
    );

    const link = screen.getByRole("link", { name: "Backend Engineer" });
    expect(link.getAttribute("href")).toBe("https://careers.acme.test/apply");
    expect(link.getAttribute("title")).toContain("careers.acme.test");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel") ?? "").toContain("noreferrer");
  });

  it("renders the title as inert text when the apply URL is not http(s)", async () => {
    // The same one decision `isSafeHttpUrl` makes everywhere else: a `javascript:` URL off a
    // third-party board is shown, never made clickable.
    await renderApplied(
      appliedResponse([
        appliedRow({ title: "Backend Engineer", apply_url: "javascript:alert(1)" }),
      ]),
    );

    expect(screen.queryByRole("link", { name: "Backend Engineer" })).toBeNull();
    // The title is in the list row and, once the row is open, in the record's heading.
    expect(screen.getByRole("heading", { name: "Backend Engineer" })).toBeTruthy();
  });

  it("offers the unmark only on the attempt the write would act on", async () => {
    /*
     * `mark_job_unapplied` resolves posting -> job -> latest attempt, so the control is offered
     * exactly where the server says that attempt is (`can_unmark`). A row that does not get it
     * SAYS SO: two rows for one job, one with a button and one with nothing, is a difference the
     * reader cannot otherwise account for.
     */
    const job = 4242;
    await renderApplied(
      appliedResponse([
        appliedRow({ job_id: job, company: "Acme Corp", status: "applied", can_unmark: false }),
        appliedRow({ job_id: job, company: "Acme Corp", status: "interviewing", can_unmark: true }),
      ]),
    );

    // Needs-you rows come first, so the interviewing attempt is row 0. One record opens at a time.
    openRow(0);
    expect(screen.getAllByRole("button", { name: "Undo this record" })).toHaveLength(1);
    openRow(1);
    expect(screen.queryByRole("button", { name: "Undo this record" })).toBeNull();
    expect(screen.getByText(/only a job's latest attempt/)).toBeTruthy();
  });

/*
 * The follow-up date on an applied lead. It SURVIVES `mark_job_applied` in the store, but the
 * queue payload is built on `delivered_unapplied`, so until this page carried it no surface showed
 * an applied lead's date or let the owner set one — and the applied lead ("applied 09-17, chase on
 * 10-01") is exactly the one a follow-up is for.
 *
 * `PAST` and `FUTURE` are absolute rather than computed from today: the due test has to keep
 * answering the same thing on every day the suite runs.
 */
const PAST = "2000-01-01";
const FUTURE = "2999-12-31";

describe("the follow-up column", () => {
  it("marks a date that has arrived as due, in words, and one that has not as pinned", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Acme Corp", follow_up: PAST }),
        appliedRow({ company: "Globex", follow_up: FUTURE }),
      ]),
    );

    // The SAME wording the queue row uses, through the same component: DUE is carried by the word
    // "due" and by the strong treatment, never by colour alone (SC 1.4.1).
    expect(screen.getByText(`follow-up due ${PAST}`)).toBeTruthy();
    expect(screen.getByText(`follow-up ${FUTURE}`)).toBeTruthy();
    expect(screen.queryByText(`follow-up due ${FUTURE}`)).toBeNull();
  });

  it("writes keyed on the JOB, which every applied row has, and offers an undo", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer", follow_up: null });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setJobFollowUp).mockResolvedValue({
      outcome: "follow_up_set",
      follow_up: FUTURE,
    });
    vi.mocked(clearJobFollowUp).mockResolvedValue({
      outcome: "follow_up_cleared",
      follow_up: null,
    });

    const input = screen.getByLabelText("Follow up on Acme Corp — Backend Engineer");
    fireEvent.change(input, { target: { value: FUTURE } });
    fireEvent.blur(input);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // Keyed on the job: the store holds one date per job, and an imported row has no posting.
    expect(vi.mocked(setJobFollowUp)).toHaveBeenCalledWith(row.job_id, FUTURE);
    expect(screen.getByText(new RegExp(`Follow up on Acme Corp — Backend Engineer on ${FUTURE}`)))
      .toBeTruthy();

    // And the undo writes: it clears the date through the other existing route rather than
    // repainting the row.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(vi.mocked(clearJobFollowUp)).toHaveBeenCalledWith(row.job_id);
  });

  it("clears a pinned date through the job-keyed unfollowup route", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer", follow_up: PAST });
    await renderApplied(appliedResponse([row]));
    vi.mocked(clearJobFollowUp).mockResolvedValue({
      outcome: "follow_up_cleared",
      follow_up: null,
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Clear follow-up for Acme Corp — Backend Engineer" }),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(vi.mocked(clearJobFollowUp)).toHaveBeenCalledWith(row.job_id);
  });

  it("pins a date on a row the queue never delivered, keyed on its job", async () => {
    // The 58 imported applications: no posting the queue delivered, so the queue's own routes
    // cannot reach them and this row carried no input at all until the job-keyed route existed.
    // The unmark beside it stays absent — that write really does need a delivered posting.
    const row = appliedRow({
      company: "Acme Corp",
      title: "Backend Engineer",
      posting_id: null,
      pdf_available: false,
      follow_up: null,
    });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setJobFollowUp).mockResolvedValue({
      outcome: "follow_up_set",
      follow_up: FUTURE,
    });

    const input = screen.getByLabelText("Follow up on Acme Corp — Backend Engineer");
    fireEvent.change(input, { target: { value: FUTURE } });
    fireEvent.blur(input);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(vi.mocked(setJobFollowUp)).toHaveBeenCalledWith(row.job_id, FUTURE);
    expect(screen.queryByRole("button", { name: /^Undo this record/ })).toBeNull();
  });

  it("filters the table to the due rows from the band, and back", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Acme Corp", follow_up: PAST }),
        appliedRow({ company: "Globex", follow_up: FUTURE }),
        appliedRow({ company: "Zenith", follow_up: null }),
      ]),
    );
    expect(dataRows()).toHaveLength(3);

    const cell = screen.getByRole("button", { name: /^follow-up due 1/ });
    fireEvent.click(cell);

    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    // Toggles, like the queue's facet: a second activation clears it.
    fireEvent.click(screen.getByRole("button", { name: /^follow-up due 1/ }));
    expect(dataRows()).toHaveLength(3);
  });

  it("sorts by follow-up date with the undated rows last", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Zenith", follow_up: null }),
        appliedRow({ company: "Globex", follow_up: FUTURE }),
        appliedRow({ company: "Acme Corp", follow_up: PAST }),
      ]),
    );

    fireEvent.change(screen.getByRole("combobox", { name: "Sort" }), {
      target: { value: "follow_up:asc" },
    });

    // Absence is not the soonest date: an undated application sorts last in BOTH directions.
    expect(
      dataRows().map((row) => /Acme Corp|Globex|Zenith/.exec(row.textContent ?? "")?.[0]),
    ).toEqual(["Acme Corp", "Globex", "Zenith"]);
  });
});

describe("a server older than this bundle", () => {
  it("still draws the row, and still offers the PDF, with no pdf_uri on the wire", async () => {
    /*
     * `pdf_uri` is the PATH, and the control is keyed on `pdf_available` — the server's own answer
     * to "would `/api/pdf/<id>` serve this". Keying it on the uri instead would drop the button
     * for a server that never learned to send the path, which is a lost résumé rather than a lost
     * tooltip. `undefined` is the only input here: `null` passes either way.
     */
    const row = withoutFields(appliedRow({ company: "Acme Corp" }), ["pdf_uri"]);
    await renderApplied(appliedResponse([row]));

    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open PDF" })).toBeTruthy();
  });

  it("offers no unmark at all when the server never learned to say which attempt", async () => {
    // `can_unmark` absent arrives as `undefined`. The control is withheld rather than offered on
    // every row: an older server's unapply still acts on the job's latest attempt, so a button
    // here would make the same wrong promise this field exists to stop.
    const row = withoutFields(appliedRow({ company: "Acme Corp" }), ["can_unmark"]);
    await renderApplied(appliedResponse([row]));

    expect(dataRows()).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Undo this record" })).toBeNull();
    expect(screen.getByText(/only a job's latest attempt/)).toBeTruthy();
  });

  it("draws the row and the band with no follow-up on the wire at all", async () => {
    /*
     * The other half of the skew (D-360): the server predates the field, so `follow_up` and
     * `counts.follow_up_due` are simply absent and every read is `undefined`. The page renders
     * NOTHING for them — no chip, no band cell — and never blanks.
     */
    const response = appliedResponse([
      withoutFields(appliedRow({ company: "Acme Corp" }), ["follow_up"]),
    ]);
    await renderApplied({
      rows: response.rows,
      counts: withoutFields(response.counts, ["follow_up_due"]),
    });

    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    expect(screen.queryByText(/^follow-up/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^follow-up due/ })).toBeNull();
  });

  it("draws every other cell when the dates and the posting status are absent", async () => {
    const row = withoutFields(appliedRow({ company: "Acme Corp" }), [
      "submitted_at",
      "created_at",
      "posting_status",
      "closed_at",
      "source",
    ]);
    await renderApplied(appliedResponse([row]));

    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    // What it could not be told reads as absent, never as a zero and never as "open".
    // The list row says nothing for what it was not told; the opened record says "—" for it.
    expect(
      within(screen.getByRole("region", { name: "Application record" })).getAllByText("—").length,
    ).toBeGreaterThan(0);
  });
});

describe("search and sort", () => {
  it("filters on company, title and location, and reports how many are showing", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Acme Corp", title: "Backend Engineer" }),
        appliedRow({ company: "Globex", title: "Data Analyst" }),
      ]),
    );
    expect(dataRows()).toHaveLength(2);

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "globex" } });

    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Globex")).toBeTruthy();
    // Scoped to the band: the toaster is a `role="status"` region too, and asserting on "the"
    // status region would be a query that breaks the first time a toast is up.
    const band = screen.getByRole("region", { name: "Applied history status" });
    expect(within(band).getByRole("status").textContent).toContain("Showing 1 of 2");
  });

  it("sorts by company when its header is taken, without touching the date order first", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Zenith", submitted_at: "2026-09-12T09:00:00+00:00" }),
        appliedRow({ company: "Acme Corp", submitted_at: "2026-09-01T09:00:00+00:00" }),
      ]),
    );
    // Newest first, which is the order the payload arrives in and the default sort.
    expect(dataRows().map((row) => row.textContent?.includes("Zenith"))).toEqual([true, false]);

    fireEvent.change(screen.getByRole("combobox", { name: "Sort" }), {
      target: { value: "company:asc" },
    });

    expect(dataRows().map((row) => row.textContent?.includes("Acme Corp"))).toEqual([true, false]);
  });
});

describe("the empty state", () => {
  it("names both ways to record an application when nothing has been applied to", async () => {
    await renderApplied(appliedResponse([]));

    const cell = screen.getByText(/Nothing applied yet/);
    // The command is shown as a command, not wrapped in literal backticks.
    expect(cell.textContent).toBe(
      "Nothing applied yet — mark a lead applied from the queue, or run boardwatch track add <posting_id>.",
    );
    expect(within(cell).getByText("boardwatch track add <posting_id>").tagName).toBe("CODE");
  });

  it("points at the search box, not at the queue, when a filter hid every row", async () => {
    await renderApplied(appliedResponse([appliedRow({ company: "Acme Corp" })]));

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "nothing-matches" } });

    // The lever that would bring rows back is the text box. The other sentence would point the
    // reader at the queue for a list that is not in fact empty.
    expect(screen.getByText(/No application matches that search/)).toBeTruthy();
    expect(screen.queryByText(/Nothing applied yet/)).toBeNull();
  });
});

describe("the application lifecycle", () => {
  async function settle(): Promise<void> {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
  }

  it("moves a status through the application route and undoes it with a real write", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "interviewing",
      from_status: "applied",
    });

    fireEvent.change(
      screen.getByRole("combobox", { name: "Status of Acme Corp — Backend Engineer" }),
      { target: { value: "interviewing" } },
    );
    await settle();

    // Keyed on the APPLICATION, the row's own key — not the posting or the job.
    // An untouched date sends none, so the server stamps the moment (T397): a page left open
    // past midnight never back-dates a move.
    expect(vi.mocked(setApplicationStatus)).toHaveBeenCalledWith(
      row.application_id,
      "interviewing",
      undefined,
      {},
    );
    expect(screen.getByText("Acme Corp — Backend Engineer: applied → interviewing")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await settle();
    // Marked as a revert, so the report drops the move it undoes (group D follow-ups 3 and 12).
    expect(vi.mocked(setApplicationStatus)).toHaveBeenLastCalledWith(
      row.application_id,
      "applied",
      undefined,
      undefined,
      true,
    );
  });

  it("sends the chosen day, and the stage only with a move to interviewing", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "interviewing",
      from_status: "applied",
    });
    const named = "Acme Corp — Backend Engineer";
    fireEvent.change(screen.getByLabelText(`Dated: the next status change for ${named}`), {
      target: { value: "2026-11-30" },
    });
    fireEvent.change(
      screen.getByLabelText(`Interview stage, if ${named} moves to interviewing`),
      { target: { value: "technical" } },
    );
    fireEvent.change(screen.getByRole("combobox", { name: `Status of ${named}` }), {
      target: { value: "interviewing" },
    });
    await settle();
    expect(vi.mocked(setApplicationStatus)).toHaveBeenLastCalledWith(
      row.application_id,
      "interviewing",
      undefined,
      { occurred_at: "2026-11-30", stage: "technical" },
    );
    // Both reset after the move, so the next one is not dated Nov 30 by accident.
    expect(
      screen.getByLabelText<HTMLInputElement>(`Dated: the next status change for ${named}`).value,
    ).not.toBe("2026-11-30");
  });

  it("keeps the typed date when the server refuses the move", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockRejectedValue(
      new Error("2026-11-02 is before this application's last recorded change (2026-11-20)"),
    );
    const named = "Acme Corp — Backend Engineer";
    const field = screen.getByLabelText<HTMLInputElement>(`Dated: the next status change for ${named}`);
    fireEvent.change(field, { target: { value: "2026-11-02" } });
    fireEvent.change(screen.getByRole("combobox", { name: `Status of ${named}` }), {
      target: { value: "rejected" },
    });
    await settle();
    expect(field.value).toBe("2026-11-02");
    expect(screen.getByText(/before this application's last recorded change/)).toBeTruthy();
  });

  it("leaves the stage off a move that is not to interviewing", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "rejected",
      from_status: "applied",
    });
    const named = "Acme Corp — Backend Engineer";
    fireEvent.change(
      screen.getByLabelText(`Interview stage, if ${named} moves to interviewing`),
      { target: { value: "onsite" } },
    );
    fireEvent.change(screen.getByRole("combobox", { name: `Status of ${named}` }), {
      target: { value: "rejected" },
    });
    await settle();
    const sent = vi.mocked(setApplicationStatus).mock.lastCall?.[3];
    expect(sent).not.toHaveProperty("stage");
  });

  it("puts the select back and says so when the write fails", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockRejectedValue(new Error("the store is busy; try again"));
    const select = screen.getByRole<HTMLSelectElement>("combobox", {
      name: "Status of Acme Corp — Backend Engineer",
    });

    fireEvent.change(select, { target: { value: "rejected" } });
    await settle();

    expect(select.value).toBe("applied");
    expect(screen.getByText("the store is busy; try again")).toBeTruthy();
  });

  it("offers no undo back to a status the route cannot set", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer", status: "interested" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "applied",
      from_status: "interested",
    });
    const select = screen.getByRole<HTMLSelectElement>("combobox", {
      name: "Status of Acme Corp — Backend Engineer",
    });
    // The held status is shown as itself, not replaced by the first settable one.
    expect(select.value).toBe("interested");

    fireEvent.change(select, { target: { value: "applied" } });
    await settle();

    expect(screen.getByText("Acme Corp — Backend Engineer: interested → applied")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("words a quiet application with its days and filters to it from the band", async () => {
    vi.setSystemTime(new Date("2026-10-01T12:00:00Z"));
    await renderApplied(
      appliedResponse([
        appliedRow({
          company: "Acme Corp",
          quiet: true,
          last_activity_at: "2026-09-06T12:00:00+00:00",
        }),
        appliedRow({ company: "Globex", quiet: false }),
      ]),
    );

    // Quiet is its own group and closed until asked for.
    expect(screen.queryByText(/^No update recorded ·/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Quiet/ }));
    expect(screen.getByText("No update recorded · 25 d")).toBeTruthy();
    expect(screen.getAllByText(/^No update recorded ·/)).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: /^no update recorded 1/ }));
    expect(dataRows()).toHaveLength(1);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^no update recorded 1/ }));
    expect(dataRows()).toHaveLength(2);
  });

  it("states the response rate as a count over its denominator", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ status: "interviewing" }),
        appliedRow({ status: "rejected" }),
        appliedRow({ status: "applied" }),
        appliedRow({ status: "withdrawn" }),
      ]),
    );
    // Withdrawn is the owner's move, so it is in neither half.
    expect(bandValue("responses")).toBe("2 of 3");
  });

  it("opens the ledger, adds a note, and reloads both the ledger and the page", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(getApplicationEvents).mockResolvedValue({
      events: [
        {
          id: 1,
          event_type: "created",
          from_status: null,
          to_status: "applied",
          occurred_at: "2026-09-10T15:30:00+00:00",
          source: "web",
          note: null,
        },
        {
          id: 2,
          event_type: "status_change",
          from_status: "applied",
          to_status: "interviewing",
          occurred_at: "2026-09-20T15:30:00+00:00",
          source: "user",
          note: "recruiter screen",
          stage: "recruiter_screen",
        },
      ],
    });
    vi.mocked(addApplicationNote).mockResolvedValue({ outcome: "noted", event_id: 3 });

    const toggle = screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    await settle();

    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(vi.mocked(getApplicationEvents)).toHaveBeenCalledWith(row.application_id);
    const ledger = screen.getByRole("list", { name: "History of Acme Corp — Backend Engineer" });
    expect(within(ledger).getByText("recorded as applied")).toBeTruthy();
    // Group D (18): the move's stage, by its label. Mutation watched failing: `stage` unread.
    expect(within(ledger).getByText("applied → interviewing (Recruiter screen)")).toBeTruthy();
    expect(within(ledger).getByText("recruiter screen")).toBeTruthy();

    const loadsBefore = vi.mocked(getApplied).mock.calls.length;
    fireEvent.change(screen.getByRole("textbox", { name: /^Add a note/ }), {
      target: { value: "  sent a thank-you  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save note" }));
    await settle();

    expect(vi.mocked(addApplicationNote)).toHaveBeenCalledWith(
      row.application_id,
      "sent a thank-you",
    );
    expect(vi.mocked(getApplicationEvents)).toHaveBeenCalledTimes(2);
    expect(vi.mocked(getApplied).mock.calls.length).toBeGreaterThan(loadsBefore);
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: /^Add a note/ }).value).toBe(
      "",
    );
  });

  it("explains an empty save beside the box instead of disabling the button", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(getApplicationEvents).mockResolvedValue({ events: [] });
    fireEvent.click(screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" }));
    await settle();

    const save = screen.getByRole<HTMLButtonElement>("button", { name: "Save note" });
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await settle();

    expect(vi.mocked(addApplicationNote)).not.toHaveBeenCalled();
    const box = screen.getByRole("textbox", { name: "Add a note to Acme Corp — Backend Engineer" });
    expect(box.getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByText(/^Write the note first/)).toBeTruthy();
  });

  it("keeps a note the server refused, so nothing typed is lost", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(getApplicationEvents).mockResolvedValue({ events: [] });
    vi.mocked(addApplicationNote).mockRejectedValue(new Error("the store is busy; try again"));
    fireEvent.click(screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" }));
    await settle();

    const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: /^Add a note/ });
    fireEvent.change(box, { target: { value: "called" } });
    fireEvent.click(screen.getByRole("button", { name: "Save note" }));
    await settle();

    expect(box.value).toBe("called");
    expect(screen.getByText("the store is busy; try again")).toBeTruthy();
  });

  it("draws no quiet badge, no no-reply cell and no responses cell for an older server", async () => {
    const response = appliedResponse([
      withoutFields(appliedRow({ company: "Acme Corp" }), ["quiet", "last_activity_at"]),
    ]);
    await renderApplied({
      rows: response.rows,
      counts: withoutFields(response.counts, ["quiet", "submitted", "responded"]),
    });

    expect(screen.getByText("Acme Corp")).toBeTruthy();
    expect(screen.queryByText(/^No update recorded/)).toBeNull();
    expect(screen.queryByText("responses")).toBeNull();
  });

  it("undoes to the status the server says it replaced, not the page's stale copy", async () => {
    // The page last saw `applied`; the CLI has since moved it to `interviewing`.
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "rejected",
      from_status: "interviewing",
    });

    fireEvent.change(
      screen.getByRole("combobox", { name: "Status of Acme Corp — Backend Engineer" }),
      { target: { value: "rejected" } },
    );
    await settle();

    expect(screen.getByText("Acme Corp — Backend Engineer: interviewing → rejected")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await settle();
    expect(vi.mocked(setApplicationStatus)).toHaveBeenLastCalledWith(
      row.application_id,
      "interviewing",
      undefined,
      undefined,
      true,
    );
  });

  it("keeps text typed while a save was in flight", async () => {
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(getApplicationEvents).mockResolvedValue({ events: [] });
    let land: (value: { outcome: "noted"; event_id: number }) => void = () => undefined;
    vi.mocked(addApplicationNote).mockReturnValue(
      new Promise((resolve) => {
        land = resolve;
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" }));
    await settle();

    const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: /^Add a note/ });
    fireEvent.change(box, { target: { value: "called" } });
    fireEvent.click(screen.getByRole("button", { name: "Save note" }));
    fireEvent.change(box, { target: { value: "called, then emailed" } });
    land({ outcome: "noted", event_id: 9 });
    await settle();

    expect(vi.mocked(addApplicationNote)).toHaveBeenCalledWith(row.application_id, "called");
    expect(box.value).toBe("called, then emailed");
  });

  it("re-reads an open history when the row's activity moves", async () => {
    const row = appliedRow({
      company: "Acme Corp",
      title: "Backend Engineer",
      last_activity_at: "2026-09-10T15:30:00+00:00",
    });
    await renderApplied(appliedResponse([row]));
    vi.mocked(getApplicationEvents).mockResolvedValue({ events: [] });
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "interviewing",
      from_status: "applied",
    });
    fireEvent.click(screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" }));
    await settle();
    expect(vi.mocked(getApplicationEvents)).toHaveBeenCalledTimes(1);

    // The refetch after the move carries the ledger's new newest event.
    vi.mocked(getApplied).mockResolvedValue(
      appliedResponse([
        { ...row, status: "interviewing", last_activity_at: "2026-10-01T12:00:00+00:00" },
      ]),
    );
    fireEvent.change(
      screen.getByRole("combobox", { name: "Status of Acme Corp — Backend Engineer" }),
      { target: { value: "interviewing" } },
    );
    await settle();

    expect(vi.mocked(getApplicationEvents)).toHaveBeenCalledTimes(2);
  });

  it("lets only the newest ledger read land when an older one answers late", async () => {
    const row = appliedRow({
      company: "Acme Corp",
      title: "Backend Engineer",
      last_activity_at: "2026-09-10T15:30:00+00:00",
    });
    await renderApplied(appliedResponse([row]));
    const event = (id: number, to: string) => ({
      id,
      event_type: "status_change",
      from_status: "applied",
      to_status: to,
      occurred_at: "2026-09-20T15:30:00+00:00",
      source: "web",
      note: null,
    });
    let answerFirst: (value: { events: ReturnType<typeof event>[] }) => void = () => undefined;
    vi.mocked(getApplicationEvents)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerFirst = resolve;
        }),
      )
      .mockResolvedValueOnce({ events: [event(2, "interviewing")] });
    vi.mocked(setApplicationStatus).mockResolvedValue({
      outcome: "transitioned",
      status: "interviewing",
      from_status: "applied",
    });
    fireEvent.click(screen.getByRole("button", { name: "History of Acme Corp — Backend Engineer" }));
    vi.mocked(getApplied).mockResolvedValue(
      appliedResponse([
        { ...row, status: "interviewing", last_activity_at: "2026-10-01T12:00:00+00:00" },
      ]),
    );
    fireEvent.change(
      screen.getByRole("combobox", { name: "Status of Acme Corp — Backend Engineer" }),
      { target: { value: "interviewing" } },
    );
    await settle();
    // The opening read answers LAST, with the ledger as it stood before the move.
    answerFirst({ events: [] });
    await settle();

    const ledger = screen.getByRole("list", { name: "History of Acme Corp — Backend Engineer" });
    expect(within(ledger).getByText("applied → interviewing")).toBeTruthy();
  });
});

describe("what was sent (T386)", () => {
  it("names the recorded résumé on its row, and says nothing on a row with no record", async () => {
    const recorded = appliedRow({
      application_id: 1,
      job_id: 1,
      company: "Acme Corp",
      sent: { pdf_sha256: "fedcba98".repeat(8), persona: "backend", posting_version_id: 812 },
    });
    const imported = appliedRow({ application_id: 2, job_id: 2, company: "Initech", sent: null });
    await renderApplied(appliedResponse([recorded, imported]));
    // The sent line is part of the opened record, so each row is opened in turn.
    openRow(0);
    expect(
      screen.getByText("Sent: résumé fedcba98, persona backend, JD version 812"),
    ).toBeTruthy();
    openRow(1);
    expect(screen.queryByText(/^Sent:/)).toBeNull();
  });
});

describe("the calm list", () => {
  it("shows four groups in their own frames, Quiet closed, and never calls quiet rejected", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Globex", status: "interviewing" }),
        appliedRow({ company: "Acme Corp" }),
        appliedRow({ company: "Initech", quiet: true }),
        appliedRow({ company: "Hooli", status: "withdrawn" }),
      ]),
    );

    // Needs you now has its own frame; the other groups share one.
    expect(within(screen.getByRole("region", { name: "Needs you now" })).getByText("Globex")).toBeTruthy();
    const rest = screen.getByRole("region", { name: "Application history" });
    expect(within(rest).getByText("Acme Corp")).toBeTruthy();
    expect(within(rest).getByText("Hooli")).toBeTruthy();
    // Quiet is closed: its row is not in the page until the heading is opened.
    expect(within(rest).queryByText("Initech")).toBeNull();
    fireEvent.click(within(rest).getByRole("button", { name: /^Quiet/ }));
    expect(within(rest).getByText("Initech")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/rejected by|no reply/i);
  });

  it("words the status with a capital, and reads a bare interest as not applied yet", async () => {
    await renderApplied(
      appliedResponse([
        appliedRow({ company: "Acme Corp", status: "interviewing" }),
        appliedRow({ company: "Globex", status: "interested" }),
      ]),
    );
    expect(screen.getByText("Interviewing")).toBeTruthy();
    // No application date is invented for it.
    expect(screen.getByText("Interested — not applied yet")).toBeTruthy();
  });

  it("says nothing on a row for an open posting or an empty follow-up", async () => {
    await renderApplied(appliedResponse([appliedRow({ company: "Acme Corp" })]), { open: false });
    const row = dataRows()[0] as HTMLElement;
    expect(row.textContent).not.toMatch(/open|—/);
  });

  it("mounts the numbers only when they are opened", async () => {
    await renderApplied(appliedResponse([appliedRow()]));
    expect(screen.queryByRole("region", { name: /Application pace/ })).toBeNull();
    expect(screen.queryByRole("region", { name: "Application counts" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Numbers" }));
    expect(screen.getByRole("region", { name: "Application counts" })).toBeTruthy();
  });

  it("keeps the typed date when the move regroups the row", async () => {
    // Applied -> interviewing moves the row from Waiting to Needs you now; the record is a panel
    // beside the list, so its typed day survives the move and a refusal.
    const row = appliedRow({ company: "Acme Corp", title: "Backend Engineer" });
    await renderApplied(appliedResponse([row]));
    vi.mocked(setApplicationStatus).mockRejectedValue(new Error("refused"));
    const day = screen.getByLabelText<HTMLInputElement>(
      "Dated: the next status change for Acme Corp — Backend Engineer",
    );
    fireEvent.change(day, { target: { value: "2026-09-11" } });
    fireEvent.change(
      screen.getByRole("combobox", { name: "Status of Acme Corp — Backend Engineer" }),
      { target: { value: "interviewing" } },
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(
      screen.getByLabelText<HTMLInputElement>(
        "Dated: the next status change for Acme Corp — Backend Engineer",
      ).value,
    ).toBe("2026-09-11");
  });
});
