import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueDetail, RejectedResponse, RejectedRow, RequirementView } from "../api/types";
import { queueRow } from "../test/rows";

/*
 * The filtered-out page (`#/rejected`): the list behind the queue's `ineligible` cell, named for
 * what it is — our rules' call, not an employer's answer. What a reader relies on: the first job is
 * selected on arrival and nothing is written, the independent review's disagreements are a list of
 * their own and open first, "Why it was filtered out" names the failing requirement with its quote,
 * a flag is recorded with a real undo and moves nothing, and "record application anyway" is the
 * queue's own mark.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(),
  getDetail: vi.fn(),
  getAnswers: vi.fn(),
  getRuns: vi.fn(),
  getFunnel: vi.fn(),
  getApplied: vi.fn(),
  getRejected: vi.fn(),
  disputeRejection: vi.fn(),
  undisputeRejection: vi.fn(),
  markApplied: vi.fn(),
  unapply: vi.fn(),
  openPdf: vi.fn(),
}));

// Imported AFTER the mock factory, which vitest hoists above both.
import {
  disputeRejection,
  getDetail,
  getRejected,
  markApplied,
  unapply,
  undisputeRejection,
} from "../api/client";
import { App } from "../App";

let counter = 0;
function rejectedRow(overrides: Partial<RejectedRow> = {}): RejectedRow {
  counter += 1;
  return {
    posting_id: 9000 + counter,
    job_id: 8000 + counter,
    title: `Software Engineer ${String(counter)}`,
    company: `Acme ${String(counter)}`,
    provider: "greenhouse",
    location: "Austin, TX",
    remote_policy: null,
    posted_days: 3,
    first_seen: "2026-09-30T12:00:00+00:00",
    apply_url: "https://careers.acme.test/apply",
    delivered_run_id: 528,
    judge_verdict: null,
    pdf_available: true,
    disputed: false,
    ...overrides,
  };
}

function response(rows: RejectedRow[]): RejectedResponse {
  return {
    rows,
    counts: {
      total: rows.length,
      gate_eligible: rows.filter((row) => row.judge_verdict === "eligible").length,
      disputed: rows.filter((row) => row.disputed).length,
    },
  };
}

function requirement(overrides: Partial<RequirementView>): RequirementView {
  return {
    requirement: "work authorization",
    covered: false,
    rule: "work_auth:us_authorization_required",
    disposition: "unmet",
    profile_field: "facts.work_auth",
    quote: null,
    rationale: null,
    ...overrides,
  };
}

function options(): HTMLElement[] {
  return screen.queryAllByRole("option");
}

async function settle(): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(200);
  });
}

async function renderRejected(rows: RejectedRow[]): Promise<void> {
  vi.mocked(getRejected).mockResolvedValue(response(rows));
  render(<App />);
  await settle();
  // The row's text is asked for once the selection has rested.
  await settle();
}

function detailFor(row: RejectedRow, over: Partial<QueueDetail> = {}): QueueDetail {
  return {
    row: queueRow({ posting_id: row.posting_id }),
    jd_body: "Applicants must be authorized to work in the United States.",
    requirements: [requirement({ quote: "must be authorized to work in the United States" })],
    board_target: null,
    ...over,
  };
}

const WRITES = [disputeRejection, undisputeRejection, markApplied, unapply];

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  vi.mocked(getDetail).mockImplementation((id: number) =>
    Promise.resolve({
      row: queueRow({ posting_id: id }),
      jd_body: null,
      requirements: [],
      board_target: null,
    }),
  );
  window.history.replaceState(null, "", "/#/rejected");
});

afterEach(() => {
  vi.useRealTimers();
});

describe("the filtered-out page", () => {
  it("selects the first job on arrival, loads its text, and writes nothing", async () => {
    const first = rejectedRow({ company: "Globex" });
    await renderRejected([first, rejectedRow({ company: "Initech" })]);
    const [top, second] = options() as [HTMLElement, HTMLElement];
    expect(top.getAttribute("aria-selected")).toBe("true");
    expect(second.getAttribute("aria-selected")).toBe("false");
    expect(vi.mocked(getDetail)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getDetail)).toHaveBeenCalledWith(first.posting_id);
    for (const write of WRITES) expect(vi.mocked(write)).not.toHaveBeenCalled();

    // Selecting another job is a read too.
    fireEvent.click(second);
    await settle();
    expect(second.getAttribute("aria-selected")).toBe("true");
    for (const write of WRITES) expect(vi.mocked(write)).not.toHaveBeenCalled();
  });

  it("opens on the jobs the review disagrees with, and All lists every job", async () => {
    await renderRejected([
      rejectedRow({ company: "Initech" }),
      rejectedRow({ company: "Globex", judge_verdict: "eligible" }),
      rejectedRow({ company: "Hooli", judge_verdict: "ineligible" }),
    ]);
    const rail = screen.getByRole("navigation", { name: "Filtered-out lists" });
    expect(within(rail).getByRole("button", { name: /^Review disagrees/ }).getAttribute("aria-current")).toBe("true");
    expect(options()).toHaveLength(1);
    expect(screen.getByRole("option", { name: /./ }).textContent).toContain("Globex");

    fireEvent.click(within(rail).getByRole("button", { name: /^All/ }));
    await settle();
    expect(options()).toHaveLength(3);
  });

  it("opens on All when the review disagrees with nothing", async () => {
    await renderRejected([rejectedRow(), rejectedRow()]);
    const rail = screen.getByRole("navigation", { name: "Filtered-out lists" });
    expect(within(rail).getByRole("button", { name: /^All/ }).getAttribute("aria-current")).toBe("true");
    expect(options()).toHaveLength(2);
  });

  it("lists the flagged calls and says what brings rows back when there are none", async () => {
    await renderRejected([rejectedRow(), rejectedRow({ disputed: true })]);
    const rail = screen.getByRole("navigation", { name: "Filtered-out lists" });
    fireEvent.click(within(rail).getByRole("button", { name: /^Flagged as wrong/ }));
    await settle();
    expect(options()).toHaveLength(1);

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "zzzz" } });
    await settle();
    expect(screen.getByText(/No filtered-out job matches that search/)).toBeTruthy();
  });

  it("names the requirement that was not met, with the employer's quote in serif", async () => {
    const row = rejectedRow({ company: "Globex", title: "Backend Engineer" });
    vi.mocked(getDetail).mockResolvedValue(
      detailFor(row, {
        requirements: [
          requirement({ rule: "degree:bachelors", disposition: "met", requirement: "A degree", quote: null }),
          requirement({ requirement: "Authorized to work in the United States", quote: "must be authorized to work in the United States" }),
          requirement({ rule: null, requirement: "kubernetes", disposition: null }),
        ],
      }),
    );
    await renderRejected([row]);
    const why = screen.getByRole("region", { name: "Why it was filtered out" });
    expect(within(why).getByText("Authorized to work in the United States")).toBeTruthy();
    expect(within(why).getByText("Not met")).toBeTruthy();
    const quote = within(why).getByText("“must be authorized to work in the United States”");
    expect(quote.tagName).toBe("BLOCKQUOTE");
    expect(quote.className).toContain("font-serif");
    // The rule and the profile field stay behind the closed "Details".
    expect(within(why).getByText("Details").closest("details")?.open).toBe(false);
    // The other check is below, not repeated in the panel above.
    expect(within(screen.getByRole("region", { name: "Other checks" })).getByText("A degree")).toBeTruthy();
    // The same words are marked in the job text.
    expect(document.querySelector("mark")?.textContent).toBe("must be authorized to work in the United States");
  });

  it("says what the second review read, and never calls a missing one agreement", async () => {
    const words: [NonNullable<RejectedRow["judge_verdict"]> | null, string][] = [
      ["eligible", "The second review found no blocker."],
      ["ineligible", "The second review found a blocker too."],
      ["uncertain", "The second review was unsure."],
      [null, "No second review was done."],
    ];
    const rows = words.map(([judge_verdict]) => rejectedRow({ judge_verdict }));
    vi.mocked(getDetail).mockResolvedValue({
      row: queueRow(),
      jd_body: null,
      requirements: [requirement({})],
      board_target: null,
    });
    await renderRejected(rows);
    fireEvent.click(screen.getByRole("button", { name: /^All/ }));
    for (const [at, [, text]] of words.entries()) {
      fireEvent.click(screen.getAllByRole("option")[at] as HTMLElement);
      await settle();
      expect(screen.getByText(new RegExp(text))).toBeTruthy();
    }
  });

  it("says so when no quote was recorded", async () => {
    const row = rejectedRow();
    vi.mocked(getDetail).mockResolvedValue(
      detailFor(row, { requirements: [requirement({ quote: null })] }),
    );
    await renderRejected([row]);
    expect(screen.getByText("No quoted text was recorded")).toBeTruthy();
  });

  it("flags a call once, moves nothing, and its Undo withdraws the flag", async () => {
    const row = rejectedRow({ company: "Globex", title: "Backend Engineer" });
    await renderRejected([row]);
    vi.mocked(disputeRejection).mockResolvedValue({ outcome: "disputed" });
    vi.mocked(undisputeRejection).mockResolvedValue({ outcome: "undisputed" });
    vi.mocked(getRejected).mockResolvedValue(response([{ ...row, disputed: true }]));

    fireEvent.click(screen.getByRole("button", { name: "This is wrong" }));
    await settle();

    expect(vi.mocked(disputeRejection)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(disputeRejection)).toHaveBeenCalledWith(row.posting_id);
    expect(screen.getByText(/^Flagged the call on Globex/)).toBeTruthy();
    // The job is still listed and the button now offers the withdrawal.
    expect(options()).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Withdraw flag" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await settle();
    expect(vi.mocked(undisputeRejection)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(undisputeRejection)).toHaveBeenCalledWith(row.posting_id);
  });

  it("withdraws a flag with the button", async () => {
    const row = rejectedRow({ disputed: true });
    await renderRejected([row]);
    vi.mocked(undisputeRejection).mockResolvedValue({ outcome: "undisputed" });
    fireEvent.click(screen.getByRole("button", { name: "Withdraw flag" }));
    await settle();
    expect(vi.mocked(undisputeRejection)).toHaveBeenCalledWith(row.posting_id);
    expect(vi.mocked(disputeRejection)).not.toHaveBeenCalled();
  });

  it("applies anyway through the queue's own mark, with its own undo, from the bar", async () => {
    const row = rejectedRow({ company: "Globex", title: "Backend Engineer" });
    await renderRejected([row]);
    vi.mocked(markApplied).mockResolvedValue({ outcome: "created", job_id: row.job_id });
    vi.mocked(unapply).mockResolvedValue({ outcome: "transitioned", job_id: row.job_id });

    const bar = screen.getByRole("group", { name: "Actions" });
    // Three buttons at most are drawn; the résumé preview is the fourth, under More.
    expect(within(bar).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "This is wrong",
      "Record application anyway",
      "More",
    ]);
    expect(within(bar).getByRole("link", { name: /Open job page/ }).getAttribute("target")).toBe("_blank");
    fireEvent.click(within(bar).getByRole("button", { name: "Record application anyway" }));
    await settle();
    expect(vi.mocked(markApplied)).toHaveBeenCalledWith(row.posting_id);

    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await settle();
    expect(vi.mocked(unapply)).toHaveBeenCalledWith(row.posting_id);
  });

  it("keeps the focus on the button while its words change", async () => {
    const row = rejectedRow({ company: "Globex", title: "Backend Engineer" });
    await renderRejected([row]);
    vi.mocked(disputeRejection).mockResolvedValue({ outcome: "disputed" });
    vi.mocked(getRejected).mockResolvedValue(response([{ ...row, disputed: true }]));
    const button = screen.getByRole("button", { name: "This is wrong" });
    button.focus();
    fireEvent.click(button);
    await settle();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Withdraw flag" }));
  });

  it("moves to the next job when the selected one leaves, and never drops the focus", async () => {
    const rows = ["First", "Second", "Third"].map((title) => rejectedRow({ title }));
    await renderRejected(rows);
    fireEvent.click(screen.getByRole("option", { name: "Second" }));
    await settle();
    vi.mocked(markApplied).mockResolvedValue({ outcome: "created", job_id: 1 });
    vi.mocked(getRejected).mockResolvedValue(response([rows[0] as RejectedRow, rows[2] as RejectedRow]));
    const button = screen.getByRole("button", { name: "Record application anyway" });
    button.focus();
    fireEvent.click(button);
    await settle();
    expect(screen.getByRole("option", { name: "Third" }).getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement?.id).toBe("filtered-record");
  });

  it("offers the résumé preview under More", async () => {
    await renderRejected([rejectedRow()]);
    fireEvent.click(within(screen.getByRole("group", { name: "Actions" })).getByRole("button", { name: "More" }));
    expect(screen.getByRole("menuitem", { name: "Preview résumé" })).toBeTruthy();
  });

  it("gives no link for an unsafe URL", async () => {
    await renderRejected([rejectedRow({ apply_url: "javascript:alert(1)" })]);
    expect(screen.queryByRole("link", { name: /Open job page/ })).toBeNull();
    expect(document.querySelector('a[href^="javascript"]')).toBeNull();
  });

  it("shows no text of a previous job when its answer comes late", async () => {
    const a = rejectedRow({ title: "Alpha Role" });
    const b = rejectedRow({ title: "Beta Role" });
    let answerA: (detail: QueueDetail) => void = () => undefined;
    vi.mocked(getDetail).mockImplementation((id: number) =>
      id === a.posting_id
        ? new Promise<QueueDetail>((resolve) => {
            answerA = resolve;
          })
        : new Promise<QueueDetail>(() => undefined),
    );
    await renderRejected([a, b]);
    fireEvent.click(screen.getAllByRole("option")[1] as HTMLElement);
    await settle();
    expect(vi.mocked(getDetail)).toHaveBeenCalledWith(b.posting_id);

    await act(async () => {
      answerA(detailFor(a, { jd_body: "ALPHA ONLY TEXT" , requirements: [requirement({ quote: "ALPHA ONLY" })] }));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.queryByText(/ALPHA ONLY/)).toBeNull();
    expect(screen.getByText("Loading the job")).toBeTruthy();
  });

  it("does not ask for the text of jobs the selection only passed over", async () => {
    const rows = [rejectedRow(), rejectedRow(), rejectedRow()];
    await renderRejected(rows);
    vi.mocked(getDetail).mockClear();
    fireEvent.click(screen.getAllByRole("option")[1] as HTMLElement);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    fireEvent.click(screen.getAllByRole("option")[2] as HTMLElement);
    await settle();
    expect(vi.mocked(getDetail).mock.calls).toEqual([[rows[2]?.posting_id]]);
  });

  it("says once that a job has no text", async () => {
    await renderRejected([rejectedRow()]);
    expect(screen.getAllByText(/No text was saved for this job/)).toHaveLength(1);
  });

  it("says in one line that the text could not be loaded, keeps the list, and retries", async () => {
    const row = rejectedRow();
    vi.mocked(getDetail).mockRejectedValueOnce(new Error("boom"));
    await renderRejected([row]);
    expect(screen.getByRole("alert").textContent).toContain("boom");
    expect(options()).toHaveLength(1);
    vi.mocked(getDetail).mockResolvedValue(detailFor(row));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await settle();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("“must be authorized to work in the United States”")).toBeTruthy();
  });

  it("states on a row only what sets it apart, and nothing for the usual case", async () => {
    const rows = [
      rejectedRow({ company: "Globex", judge_verdict: "eligible" }),
      ...Array.from({ length: 5 }, () => rejectedRow({ judge_verdict: "ineligible" })),
    ];
    await renderRejected(rows);
    fireEvent.click(within(screen.getByRole("navigation", { name: "Filtered-out lists" })).getByRole("button", { name: /^All/ }));
    await settle();
    const all = options();
    expect(all).toHaveLength(6);
    expect(all[0]?.textContent).toContain("Review disagrees");
    expect(all.slice(1).some((option) => /Review|Flagged/.test(option.textContent ?? ""))).toBe(false);
  });
});
