import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../api/types";
import { appliedResponse, queueResponse, queueRow } from "../test/rows";

/*
 * The wide Jobs screen, over the real hooks with the server mocked: what the reader does, what is
 * written because of it, and where the cursor is afterwards.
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
  // In steps: an effect only runs when `act` ends, and it is what starts the next request.
  for (let left = ms; left >= 0; left -= 50) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(Math.min(left, 50));
    });
  }
}

const WRITES = [
  "markApplied", "markSkipped", "report", "setFollowUp", "skipMany", "manualMany", "markNotSenior",
  "disputeRejection",
] as const;
const writes = (): number =>
  WRITES.reduce((sum, name) => sum + vi.mocked(client[name]).mock.calls.length, 0);

const option = (title: string) => screen.getByRole("option", { name: title });
const listed = () => within(screen.getByRole("listbox")).getAllByRole("option");
const selectedTitle = () => within(screen.getByRole("listbox")).getByRole("option", { selected: true }).getAttribute("aria-labelledby");
const heading = () => screen.getByRole("heading", { level: 1 }).textContent;

function serve(rows: QueueRow[], review: QueueRow[] = []) {
  vi.mocked(client.getQueue).mockResolvedValue(queueResponse(rows, review));
  vi.mocked(client.getDetail).mockImplementation((id: number) => {
    const row = [...rows, ...review].find((entry) => entry.posting_id === id);
    return row === undefined
      ? Promise.reject(new Error("no such job"))
      : Promise.resolve({ row, jd_body: `Text of ${row.title}.`, requirements: [], board_target: null });
  });
}

const three = (): QueueRow[] =>
  ["Alpha", "Beta", "Gamma"].map((name) =>
    queueRow({ title: `${name} Engineer`, company: `${name} Co`, apply_url: "https://jobs.example/1" }),
  );
const senior = (title: string): QueueRow =>
  queueRow({ title, company: "Delta Co", review_reason: "seniority_judged_above_band" });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: false });
  window.matchMedia = ((query: string) => ({ ...shared(query), matches: true }));
  window.location.hash = "#/queue";
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
  for (const name of ["markApplied", "unapply", "markNotSenior", "unmarkNotSenior", "markSkipped"] as const) {
    vi.mocked(client[name]).mockResolvedValue({ outcome: "created", job_id: 1 } as never);
  }
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  window.matchMedia = shared;
  window.location.hash = "";
});

describe("selecting", () => {
  it("opens on the first job, and walking the list moves the job and records nothing", async () => {
    serve(three());
    render(<App />);
    await settle(300);
    expect(heading()).toBe("Alpha Engineer");
    expect(screen.getByText("Text of Alpha Engineer.")).toBeTruthy();

    const entries = window.history.length;
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "j" });
    await settle(300);
    expect(heading()).toBe("Beta Engineer");
    expect(document.activeElement).toBe(option("Beta Engineer"));
    expect(screen.getByText("Text of Beta Engineer.")).toBeTruthy();
    expect(window.history.length).toBe(entries);
    expect(writes()).toBe(0);
  });

  it("asks for the text of the job it stops on, not of every job passed on the way", async () => {
    const rows = three();
    serve(rows);
    render(<App />);
    await settle(300);
    vi.mocked(client.getDetail).mockClear();
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "j" });
    await settle(20);
    fireEvent.keyDown(option("Beta Engineer"), { key: "j" });
    await settle(300);
    expect(vi.mocked(client.getDetail).mock.calls).toEqual([[rows[2]?.posting_id]]);
  });
});

describe("recording from the list", () => {
  it("writes once, moves to the next job with the cursor in the list, and one Undo takes it back", async () => {
    const rows = three();
    serve(rows);
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "a" });
    await settle(600);
    expect(vi.mocked(client.markApplied).mock.calls.map(([id]) => id)).toEqual([rows[0]?.posting_id]);
    expect(screen.queryByRole("option", { name: "Alpha Engineer" })).toBeNull();
    expect(heading()).toBe("Beta Engineer");
    expect(document.activeElement).toBe(option("Beta Engineer"));

    fireEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await settle(600);
    expect(vi.mocked(client.unapply).mock.calls.map(([id]) => id)).toEqual([rows[0]?.posting_id]);
    expect(option("Alpha Engineer")).toBeTruthy();
  });

  it("puts the job back and says so when the write fails", async () => {
    serve(three());
    vi.mocked(client.markApplied).mockRejectedValue(new Error("the store is busy; try again"));
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    fireEvent.keyDown(option("Alpha Engineer"), { key: "a" });
    await settle(600);
    expect(option("Alpha Engineer")).toBeTruthy();
    expect(screen.getByText(/nothing was saved, and the job is back on your list/)).toBeTruthy();
    expect(heading()).toBe("Beta Engineer"); // where the reader went on to
    expect(document.activeElement).not.toBe(document.body);
  });
});

describe("decisions that were not meant", () => {
  const written = (name: (typeof WRITES)[number]) =>
    vi.mocked(client[name]).mock.calls.map(([id]) => id as unknown);

  it("a second key lands on no job while the first one's job is leaving", async () => {
    const rows = three();
    serve(rows);
    render(<App />);
    await settle(300);
    option("Alpha Engineer").focus();
    const row = option("Alpha Engineer");
    fireEvent.keyDown(row, { key: "s" });
    fireEvent.keyDown(row, { key: "a" });
    fireEvent.keyDown(row, { key: "s" });
    await settle(1000);
    expect(written("markSkipped")).toEqual([rows[0]?.posting_id]);
    expect(written("markApplied")).toEqual([]);
  });

  it("a double click on Skip skips one job, and the next one can be skipped after a moment", async () => {
    const rows = three();
    serve(rows);
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    await settle(700);
    expect(written("markSkipped")).toEqual([rows[0]?.posting_id]);
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    await settle(300);
    expect(written("markSkipped")).toEqual([rows[0]?.posting_id, rows[1]?.posting_id]);
  });

  it("a held Enter presses nothing", async () => {
    serve(three(), [senior("Lead Engineer")]);
    render(<App />);
    await settle(300);
    const more = screen.getByRole("button", { name: "More" });
    more.focus();
    // `fireEvent` answers false when the key's own action was prevented.
    expect(fireEvent.keyDown(more, { key: "Enter", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(more, { key: "Enter" })).toBe(true);
  });

  it("a write that fails while the reader is typing leaves the cursor in the search box", async () => {
    serve(three());
    let refuse: (reason: Error) => void = () => undefined;
    vi.mocked(client.markSkipped).mockReturnValue(
      new Promise((_resolve, reject) => {
        refuse = reject;
      }),
    );
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    await settle(300);
    fireEvent.keyDown(document.body, { key: "/" });
    const search = screen.getByRole("searchbox", { name: "Search jobs" });
    expect(document.activeElement).toBe(search);
    refuse(new Error("offline"));
    await settle(300);
    expect(document.activeElement).toBe(search);
    expect(heading()).toBe("Beta Engineer");
  });

  it("recording what another tab recorded offers no Undo", async () => {
    serve(three());
    vi.mocked(client.markApplied).mockResolvedValue({ outcome: "unchanged", job_id: 1 });
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "Record application" }));
    await settle(600);
    expect(screen.getByText(/Already recorded for Alpha Co/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Undo/ })).toBeNull();
  });

  it("a move the server refused is not announced as done", async () => {
    serve(three());
    vi.mocked(client.manualMany).mockResolvedValue({ manual: [], failed: [1] });
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Move to Apply by hand" }));
    await settle(300);
    expect(screen.getByText(/Nothing moved/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Undo/ })).toBeNull();
  });
});

describe("senior roles", () => {
  it("are never in Next up, and one can be moved there and back", async () => {
    const rows = three();
    const held = [senior("Lead Engineer"), senior("Staff Engineer")];
    serve(rows, held);
    render(<App />);
    await settle(300);
    expect(listed()).toHaveLength(3);
    expect(screen.queryByRole("option", { name: "Lead Engineer" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /Senior roles/ }));
    await settle(300);
    expect(listed()).toHaveLength(2);
    expect(heading()).toBe("Lead Engineer");

    // The server's answer once the mark is written: the job is in the apply list.
    const moved = { ...(held[0] as QueueRow), review_reason: null, marked_not_senior: true };
    vi.mocked(client.getQueue).mockResolvedValue(queueResponse([...rows, moved], held.slice(1)));
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Move to Next up" }));
    await settle(300);
    expect(vi.mocked(client.markNotSenior).mock.calls).toEqual([[held[0]?.posting_id]]);
    expect(listed()).toHaveLength(1);
    expect(heading()).toBe("Staff Engineer");
    fireEvent.click(screen.getByRole("button", { name: /Next up/ }));
    await settle(300);
    expect(option("Lead Engineer")).toBeTruthy();

    vi.mocked(client.getQueue).mockResolvedValue(queueResponse(rows, held));
    fireEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await settle(300);
    expect(vi.mocked(client.unmarkNotSenior).mock.calls).toEqual([[held[0]?.posting_id]]);
    expect(screen.queryByRole("option", { name: "Lead Engineer" })).toBeNull();
  });

  it("stay where they were when the move cannot be saved", async () => {
    serve(three(), [senior("Lead Engineer"), senior("Staff Engineer")]);
    vi.mocked(client.markNotSenior).mockRejectedValue(new Error("not a route"));
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: /Senior roles/ }));
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Move to Next up" }));
    await settle(300);
    expect(option("Lead Engineer")).toBeTruthy();
    expect(screen.getByText(/not a route/)).toBeTruthy();
  });
});

describe("the apply kit", () => {
  it("asks whether it was sent only after the form was opened, and records on yes", async () => {
    const rows = three();
    serve(rows);
    render(<App />);
    await settle(300);
    expect(screen.queryByText("Did you send it?")).toBeNull();
    const form = screen.getByRole("link", { name: /Open form/ });
    form.addEventListener("click", (event) => {
      event.preventDefault(); // jsdom follows no link
    });
    fireEvent.click(form);
    await settle(0);
    expect(screen.getByText("Did you send it?")).toBeTruthy();
    expect(writes()).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Yes, record it" }));
    await settle(600);
    expect(vi.mocked(client.markApplied).mock.calls.map(([id]) => id)).toEqual([rows[0]?.posting_id]);
    expect(screen.queryByText("Did you send it?")).toBeNull(); // the next job was never opened
  });

  it("says why the saved answers are missing instead of loading forever", async () => {
    serve(three());
    vi.mocked(client.getAnswers).mockRejectedValue(new Error("answers.yaml: phone is not text"));
    render(<App />);
    await settle(300);
    const kit = screen.getByRole("region", { name: "Apply kit" });
    expect(within(kit).getByText(/phone is not text/)).toBeTruthy();
  });
});

it("keeps the list and the address on the same job", async () => {
  const rows = three();
  serve(rows);
  window.location.hash = `#/queue?lead=${String(rows[1]?.posting_id)}`;
  render(<App />);
  await settle(300);
  expect(heading()).toBe("Beta Engineer");
  expect(selectedTitle()).toBe(`job-title-${String(rows[1]?.posting_id)}`);
});
