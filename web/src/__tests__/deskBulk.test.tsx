import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../api/types";
import { appliedResponse, queueResponse, queueRow } from "../test/rows";

/*
 * Acting on several jobs at once on the wide Jobs screen: what is picked, what one write sends, and
 * what comes back. Expected ids come from the rows built here, never from the page.
 */
vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(),
  getApplied: vi.fn(),
  getDetail: vi.fn(),
  getAnswers: vi.fn(),
  getRuns: vi.fn(() => Promise.reject(new Error("not needed"))),
  getCompanions: vi.fn(() => Promise.reject(new Error("not needed"))),
  getVersion: vi.fn(() => Promise.reject(new Error("not needed"))),
  markApplied: vi.fn(),
  markSkipped: vi.fn(),
  unskip: vi.fn(),
  unapply: vi.fn(),
  report: vi.fn(),
  unreport: vi.fn(),
  setFollowUp: vi.fn(),
  clearFollowUp: vi.fn(),
  skipMany: vi.fn(),
  unskipMany: vi.fn(),
  manualMany: vi.fn(),
  unmanualMany: vi.fn(),
  markNotSenior: vi.fn(),
  unmarkNotSenior: vi.fn(),
  disputeRejection: vi.fn(),
  undisputeRejection: vi.fn(),
  revealFolder: vi.fn(),
  openPdf: vi.fn(),
}));

import * as client from "../api/client";
import { App } from "../App";

const shared: typeof window.matchMedia = window.matchMedia.bind(window);

async function settle(ms = 0): Promise<void> {
  for (let left = ms; left >= 0; left -= 50) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(Math.min(left, 50));
    });
  }
}

const WRITES = [
  "markApplied", "markSkipped", "report", "setFollowUp", "skipMany", "unskipMany", "manualMany",
  "unmanualMany", "markNotSenior", "disputeRejection",
] as const;
const writes = (): number =>
  WRITES.reduce((sum, name) => sum + vi.mocked(client[name]).mock.calls.length, 0);

const NAMES = ["Alpha", "Beta", "Gamma", "Delta", "Echo"] as const;
const five = (): QueueRow[] =>
  NAMES.map((name) =>
    queueRow({ title: `${name} Engineer`, company: `${name} Co`, apply_url: "https://jobs.example/1" }),
  );

const option = (title: string) => screen.getByRole("option", { name: title });
const listed = () => within(screen.getByRole("listbox")).getAllByRole("option");
const bar = () => within(screen.getByRole("group", { name: "Picked jobs" }));
const noBar = () => screen.queryByRole("group", { name: "Picked jobs" });
const pickedTitles = () =>
  listed()
    .filter((entry) => entry.getAttribute("aria-selected") === "true")
    .map((entry) => entry.textContent);
const ids = (rows: QueueRow[], from: number, to: number): number[] =>
  rows.slice(from, to + 1).map((row) => row.job_id);

function serve(rows: QueueRow[], manual: QueueRow[] = []) {
  vi.mocked(client.getQueue).mockResolvedValue({ ...queueResponse(rows), manual });
  vi.mocked(client.getDetail).mockImplementation((id: number) => {
    const row = [...rows, ...manual].find((entry) => entry.posting_id === id);
    return row === undefined
      ? Promise.reject(new Error("no such job"))
      : Promise.resolve({ row, jd_body: `Text of ${row.title}.`, requirements: [], board_target: null });
  });
}

/** Picks Alpha through the job at `to`, from the job that is current when the page opens. */
function pickThrough(to: string) {
  fireEvent.click(option(to), { shiftKey: true });
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: false });
  window.matchMedia = ((query: string) => ({ ...shared(query), matches: true }));
  window.location.hash = "#/queue";
  window.localStorage.clear();
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
  vi.mocked(client.markSkipped).mockResolvedValue({ outcome: "created", job_id: 1 } as never);
  vi.mocked(client.unskipMany).mockResolvedValue({ skipped: [] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  window.matchMedia = shared;
  window.location.hash = "";
});

describe("picking", () => {
  it("shows no checkbox at rest, and no bar", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    expect(noBar()).toBeNull();
    expect(screen.getByRole("listbox").getAttribute("aria-multiselectable")).toBeNull();
    expect(document.querySelectorAll('[role="option"] svg')).toHaveLength(0);
  });

  it("a Shift click picks the run from the current job, and records nothing", async () => {
    const rows = five();
    serve(rows);
    render(<App />);
    await settle(300);
    pickThrough("Gamma Engineer");
    await settle(300);
    expect(bar().getByText("3 picked")).toBeTruthy();
    expect(pickedTitles().map((text) => text?.slice(0, 5))).toEqual(["Alpha", "Beta ", "Gamma"]);
    expect(writes()).toBe(0);
    expect(vi.mocked(client.getQueue)).toHaveBeenCalledTimes(1);
  });

  it("says picked and current apart: aria-selected is picked, aria-current is the one beside the list", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "j" });
    await settle(300);
    fireEvent.keyDown(option("Beta Engineer"), { key: "x" });
    await settle(0);
    const list = screen.getByRole("listbox");
    expect(list.getAttribute("aria-multiselectable")).toBe("true");
    expect(option("Beta Engineer").getAttribute("aria-selected")).toBe("true");
    expect(option("Beta Engineer").getAttribute("aria-current")).toBe("true");
    fireEvent.keyDown(option("Beta Engineer"), { key: "j" });
    await settle(300);
    expect(option("Gamma Engineer").getAttribute("aria-current")).toBe("true");
    expect(option("Gamma Engineer").getAttribute("aria-selected")).toBe("false");
    expect(option("Beta Engineer").getAttribute("aria-current")).toBeNull();
    expect(option("Beta Engineer").getAttribute("aria-selected")).toBe("true");
    expect(screen.getAllByRole("status").some((node) => node.textContent === "1 picked")).toBe(true);
  });

  it("Cmd+click toggles, and Shift with the arrows extends and shrinks the run", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    fireEvent.click(option("Gamma Engineer"), { metaKey: true });
    fireEvent.click(option("Echo Engineer"), { metaKey: true });
    expect(pickedTitles().map((text) => text?.slice(0, 5))).toEqual(["Gamma", "Echo "]);
    fireEvent.click(option("Gamma Engineer"), { metaKey: true });
    expect(pickedTitles().map((text) => text?.slice(0, 5))).toEqual(["Echo "]);
    fireEvent.keyDown(option("Alpha Engineer"), { key: "Escape" });
    await settle(0);
    expect(noBar()).toBeNull();

    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "ArrowDown", shiftKey: true });
    await settle(300);
    fireEvent.keyDown(option("Beta Engineer"), { key: "ArrowDown", shiftKey: true });
    await settle(300);
    expect(bar().getByText("3 picked")).toBeTruthy();
    fireEvent.keyDown(option("Gamma Engineer"), { key: "ArrowUp", shiftKey: true });
    await settle(300);
    expect(bar().getByText("2 picked")).toBeTruthy();
    expect(writes()).toBe(0);
  });

  it("Cmd+A and Ctrl+A pick nothing", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "a", metaKey: true });
    fireEvent.keyDown(option("Alpha Engineer"), { key: "a", ctrlKey: true });
    fireEvent.keyDown(option("Alpha Engineer"), { key: "x", metaKey: true });
    await settle(600);
    expect(noBar()).toBeNull();
    expect(writes()).toBe(0);
  });

  it("a held x picks once", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "x" });
    fireEvent.keyDown(option("Alpha Engineer"), { key: "x", repeat: true });
    fireEvent.keyDown(option("Alpha Engineer"), { key: "x", repeat: true });
    expect(bar().getByText("1 picked")).toBeTruthy();
  });

  it("clears on a new list or order, and Escape or Cancel cancels", async () => {
    window.localStorage.setItem(
      "boardwatch.queue.views",
      JSON.stringify([{ name: "By company", view: { sort: '{"key":"company","direction":"asc"}' } }]),
    );
    serve(five());
    render(<App />);
    await settle(300);
    pickThrough("Beta Engineer");
    fireEvent.keyDown(option("Alpha Engineer"), { key: "Escape" });
    await settle(0);
    expect(noBar()).toBeNull();

    pickThrough("Beta Engineer");
    fireEvent.click(screen.getByRole("button", { name: /^Apply by hand/ }));
    await settle(300);
    expect(noBar()).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Next up/ }));
    await settle(300);
    expect(noBar()).toBeNull();
    expect(screen.getByRole("listbox").getAttribute("aria-multiselectable")).toBeNull();

    // The bar has no search or order of its own, so a view is how they change under a pick.
    pickThrough("Beta Engineer");
    fireEvent.click(screen.getByRole("button", { name: "By company" }));
    await settle(300);
    expect(noBar()).toBeNull();
    expect(screen.getByRole("combobox", { name: "Order" })).toHaveProperty("value", "company:asc");

    pickThrough("Beta Engineer");
    bar().getByRole("button", { name: "Cancel" }).focus();
    fireEvent.click(bar().getByRole("button", { name: "Cancel" }));
    await settle(0);
    expect(noBar()).toBeNull();
    expect(document.activeElement).not.toBe(document.body);
  });

  it("drops a picked job that leaves the list", async () => {
    serve(five());
    render(<App />);
    await settle(300);
    pickThrough("Beta Engineer");
    await settle(300);
    expect(bar().getByText("2 picked")).toBeTruthy();
    // The Skip on the job itself acts on the current job only, which is Alpha, and it leaves.
    fireEvent.click(within(screen.getByRole("group", { name: "Actions" })).getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(vi.mocked(client.markSkipped)).toHaveBeenCalledTimes(1);
    expect(bar().getByText("1 picked")).toBeTruthy();
    expect(pickedTitles().map((text) => text?.slice(0, 4))).toEqual(["Beta"]);
  });
});

describe("skipping what is picked", () => {
  it("one request with exactly the picked ids; Undo sends exactly what the server wrote", async () => {
    const rows = five();
    serve(rows);
    // The server wrote all but Beta.
    const wrote = [rows[0], rows[2]].map((row) => (row as QueueRow).job_id);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: wrote, failed: [(rows[1] as QueueRow).job_id] });
    render(<App />);
    await settle(300);
    // The re-read never answers, so what is on screen is the page's own doing: refused rows are back.
    vi.mocked(client.getQueue).mockReturnValue(new Promise(() => undefined));
    pickThrough("Gamma Engineer");
    fireEvent.click(bar().getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(vi.mocked(client.skipMany).mock.calls).toEqual([[ids(rows, 0, 2)]]);
    expect(writes()).toBe(1);
    expect(vi.mocked(client.markSkipped)).not.toHaveBeenCalled();
    expect(noBar()).toBeNull();
    // Beta was refused: it is back, and the message says how many and which.
    expect(option("Beta Engineer")).toBeTruthy();
    expect(screen.queryByRole("option", { name: "Alpha Engineer" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Gamma Engineer" })).toBeNull();
    expect(screen.getByText("Skipped 2 jobs. 1 job already decided elsewhere: Beta Engineer.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await settle(600);
    expect(vi.mocked(client.unskipMany).mock.calls).toEqual([[wrote]]);
  });

  it("names up to three refused jobs and counts the rest", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: [(rows[4] as QueueRow).job_id], failed: [] });
    render(<App />);
    await settle(300);
    pickThrough("Echo Engineer");
    fireEvent.click(bar().getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(
      screen.getByText("Skipped 1 job. 4 jobs already decided elsewhere: Alpha Engineer, Beta Engineer, Gamma Engineer and 1 more."),
    ).toBeTruthy();
  });

  it("says so when every one was refused, and offers no Undo", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: [], failed: ids(rows, 0, 1) });
    render(<App />);
    await settle(300);
    pickThrough("Beta Engineer");
    fireEvent.click(bar().getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(screen.getByText("Nothing moved. 2 jobs already decided elsewhere: Alpha Engineer, Beta Engineer.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Undo/ })).toBeNull();
    expect(listed()).toHaveLength(5);
  });

  it("puts every row back when the write fails", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.skipMany).mockRejectedValue(new Error("the store is busy"));
    render(<App />);
    await settle(300);
    pickThrough("Beta Engineer");
    fireEvent.click(bar().getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(listed()).toHaveLength(5);
    expect(screen.getByText(/the store is busy/)).toBeTruthy();
  });

  it("a held s writes once, and focus lands on the next row", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: ids(rows, 0, 1) });
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "x" });
    fireEvent.keyDown(option("Alpha Engineer"), { key: "ArrowDown", shiftKey: true });
    await settle(300);
    const focused = option("Beta Engineer");
    expect(fireEvent.keyDown(focused, { key: "s", repeat: true })).toBe(false);
    fireEvent.keyDown(focused, { key: "s", repeat: true });
    expect(vi.mocked(client.skipMany)).not.toHaveBeenCalled();
    fireEvent.keyDown(focused, { key: "s" });
    fireEvent.keyDown(focused, { key: "s" });
    await settle(700);
    expect(vi.mocked(client.skipMany).mock.calls).toEqual([[ids(rows, 0, 1)]]);
    expect(writes()).toBe(1);
    expect(document.activeElement).toBe(option("Gamma Engineer"));
  });

  it("hands the focus to the next job when that one is on the next page of the list", async () => {
    const rows = Array.from({ length: 52 }, (_, at) =>
      queueRow({ title: `Job ${String(at + 1)}`, company: `Firm ${String(at + 1)}`, posted_days: 0 }),
    );
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: [rows[49]?.job_id ?? 0], failed: [] });
    render(<App />);
    await settle(400);
    fireEvent.click(option("Job 50"));
    await settle(200);
    fireEvent.click(option("Job 50"), { metaKey: true });
    const skip = bar().getByRole("button", { name: "Skip" });
    skip.focus();
    fireEvent.click(skip);
    await settle(200);
    expect(client.skipMany).toHaveBeenCalledWith([rows[49]?.job_id]);
    expect(document.activeElement).toBe(option("Job 51"));
  });

  it("while jobs are picked, a, r and o do nothing, and s skips the picked ones, not the current one", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: [(rows[3] as QueueRow).job_id] });
    render(<App />);
    await settle(300);
    fireEvent.click(option("Delta Engineer"), { metaKey: true });
    option("Alpha Engineer").focus();
    for (const key of ["a", "r", "o"]) fireEvent.keyDown(option("Alpha Engineer"), { key });
    await settle(700);
    expect(writes()).toBe(0);
    fireEvent.keyDown(option("Alpha Engineer"), { key: "s" });
    await settle(700);
    expect(vi.mocked(client.skipMany).mock.calls).toEqual([[[(rows[3] as QueueRow).job_id]]]);
    expect(vi.mocked(client.markSkipped)).not.toHaveBeenCalled();
    expect(option("Alpha Engineer")).toBeTruthy();
  });

  it("with nothing picked the letters still act on the one current job", async () => {
    const rows = five();
    serve(rows);
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "s" });
    await settle(700);
    expect(vi.mocked(client.markSkipped).mock.calls.map(([id]) => id)).toEqual([(rows[0] as QueueRow).posting_id]);
    expect(vi.mocked(client.skipMany)).not.toHaveBeenCalled();
  });

  it("counts a folded row as itself and says the other places stay", async () => {
    const twin = { title: "Alpha Engineer", company: "Alpha Co", apply_url: "https://jobs.example/1" };
    const rows = [
      queueRow({ ...twin, location: "Austin" }),
      queueRow({ ...twin, location: "Boston" }),
      queueRow({ ...twin, location: "Chicago" }),
      queueRow({ title: "Beta Engineer", company: "Beta Co", apply_url: "https://jobs.example/1" }),
    ];
    serve(rows);
    vi.mocked(client.skipMany).mockResolvedValue({ skipped: [(rows[0] as QueueRow).job_id] });
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Show repeats once" }));
    await settle(300);
    expect(listed()).toHaveLength(2);
    fireEvent.click(option("Alpha Engineer"), { metaKey: true });
    expect(bar().getByText("1 picked")).toBeTruthy();
    expect(bar().getByText("+2 more places stay")).toBeTruthy();
    fireEvent.click(bar().getByRole("button", { name: "Skip" }));
    await settle(700);
    // Only the picked job: the two places the row stood for were not asked about.
    expect(vi.mocked(client.skipMany).mock.calls).toEqual([[[(rows[0] as QueueRow).job_id]]]);
  });
});

describe("moving what is picked", () => {
  it("moves them to Apply by hand in one write and Undo moves exactly those back", async () => {
    const rows = five();
    serve(rows);
    vi.mocked(client.manualMany).mockResolvedValue({ manual: ids(rows, 0, 2) });
    vi.mocked(client.unmanualMany).mockResolvedValue({ manual: ids(rows, 0, 2) });
    render(<App />);
    await settle(300);
    pickThrough("Gamma Engineer");
    fireEvent.click(bar().getByRole("button", { name: "Move to Apply by hand" }));
    await settle(700);
    expect(vi.mocked(client.manualMany).mock.calls).toEqual([[ids(rows, 0, 2)]]);
    expect(screen.getByText("Moved 3 jobs to Apply by hand")).toBeTruthy();
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toBe(option("Delta Engineer"));
    fireEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await settle(600);
    expect(vi.mocked(client.unmanualMany).mock.calls).toEqual([[ids(rows, 0, 2)]]);
  });

  it("offers the way out when every picked job is already in Apply by hand", async () => {
    const hand = ["Hotel", "India"].map((name) =>
      queueRow({ title: `${name} Engineer`, company: `${name} Co`, apply_url: "https://jobs.example/1" }),
    );
    serve(five(), hand);
    vi.mocked(client.unmanualMany).mockResolvedValue({ manual: hand.map((row) => row.job_id) });
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: /^Apply by hand/ }));
    await settle(300);
    fireEvent.click(option("Hotel Engineer"), { metaKey: true });
    fireEvent.click(option("India Engineer"), { metaKey: true });
    fireEvent.click(bar().getByRole("button", { name: "Move out of Apply by hand" }));
    await settle(700);
    expect(vi.mocked(client.unmanualMany).mock.calls).toEqual([[hand.map((row) => row.job_id)]]);
    expect(vi.mocked(client.manualMany)).not.toHaveBeenCalled();
  });
});
