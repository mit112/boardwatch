import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../api/types";
import { appliedResponse, queueResponse, queueRow } from "../test/rows";

/*
 * Saved views on the wide Jobs screen: the narrow page's own storage, read and written by both.
 * Expected values come from what the tests store and the rows they build, never from the page.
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

const KEY = "boardwatch.queue.views";
const NAMES = ["Alpha", "Beta", "Gamma"] as const;
const three = (): QueueRow[] =>
  NAMES.map((name) =>
    queueRow({ title: `${name} Engineer`, company: `${name} Co`, apply_url: "https://jobs.example/1" }),
  );
const listed = () => within(screen.getByRole("listbox")).queryAllByRole("option");
const rail = () => within(screen.getByRole("navigation", { name: "Job lists" }));
const search = () => screen.getByRole("searchbox", { name: "Search jobs" });
const stored = (): { name: string; view: Record<string, string> }[] =>
  JSON.parse(window.localStorage.getItem(KEY) ?? "[]") as { name: string; view: Record<string, string> }[];

/** What the narrow page writes: every key of its own format, none of them from this screen. */
const OLD_PAGE_VIEW = {
  query: "beta",
  location: "",
  minScore: "99",
  board: "",
  mode: "",
  applyFirst: "1",
  hideThin: "1",
  hideUnverifiable: "1",
  hideSimilar: "",
  facet: "judge_eligible",
  reason: "",
  sort: '{"key":"company","direction":"asc"}',
  lens: "all",
  reviewOnly: "",
};

function serve(rows: QueueRow[]) {
  vi.mocked(client.getQueue).mockResolvedValue(queueResponse(rows));
  vi.mocked(client.getDetail).mockImplementation((id: number) => {
    const row = rows.find((entry) => entry.posting_id === id);
    return row === undefined
      ? Promise.reject(new Error("no such job"))
      : Promise.resolve({ row, jd_body: `Text of ${row.title}.`, requirements: [], board_target: null });
  });
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: false });
  window.matchMedia = ((query: string) => ({ ...shared(query), matches: true }));
  window.location.hash = "#/queue";
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  window.matchMedia = shared;
  window.location.hash = "";
});

describe("a view saved on the narrow page", () => {
  it("applies on the wide screen, and the keys this screen has not got change nothing", async () => {
    window.localStorage.setItem(KEY, JSON.stringify([{ name: "Betas", view: OLD_PAGE_VIEW }]));
    serve(three());
    render(<App />);
    await settle(300);
    expect(listed()).toHaveLength(3);
    expect(rail().getByText("Your views")).toBeTruthy();

    fireEvent.click(rail().getByRole("button", { name: "Betas" }));
    await settle(300);
    expect((search() as HTMLInputElement).value).toBe("beta");
    expect(listed().map((entry) => entry.textContent?.slice(0, 4))).toEqual(["Beta"]);
    expect(screen.getByRole("combobox", { name: "Order" })).toHaveProperty("value", "company:asc");
    // The score floor, the hidden thin ones and the rest do not hide a job where nothing shows them.
    expect(rail().getByRole("button", { name: "Betas" }).getAttribute("aria-current")).toBe("true");
  });

  it("names the list by its lens", async () => {
    window.localStorage.setItem(KEY, JSON.stringify([{ name: "Mine", view: { ...OLD_PAGE_VIEW, query: "", lens: "hand" } }]));
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.click(rail().getByRole("button", { name: "Mine" }));
    await settle(300);
    expect(screen.getByRole("region", { name: "Apply by hand" })).toBeTruthy();
    expect(screen.getByText("Nothing to apply to by hand.")).toBeTruthy();
  });

  it("one that names a facet, a list or a sort this screen has not got still applies", async () => {
    window.localStorage.setItem(
      KEY,
      JSON.stringify([
        { name: "Odd", view: { ...OLD_PAGE_VIEW, query: "", facet: "review", lens: "unresolved", reviewOnly: "1", sort: "nonsense", list: "elsewhere" } },
      ]),
    );
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.click(rail().getByRole("button", { name: "Odd" }));
    await settle(300);
    expect(listed()).toHaveLength(3);
    expect(screen.getByRole("combobox", { name: "Order" })).toHaveProperty("value", "rank:asc");
  });
});

describe("saving", () => {
  it("offers Save only once a search, filter or order is set", async () => {
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(screen.queryByText("Save this view")).toBeNull();
    fireEvent.change(search(), { target: { value: "beta" } });
    expect(screen.getByText("Save this view")).toBeTruthy();
  });

  it("keeps it under the narrow page's key and format, and marks it current until a filter moves", async () => {
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.change(screen.getByRole("combobox", { name: "Order" }), { target: { value: "company:asc" } });
    fireEvent.change(search(), { target: { value: "gamma" } });
    fireEvent.click(screen.getByRole("button", { name: /Filter/ }));
    fireEvent.change(screen.getByLabelText("Save this view"), { target: { value: "Gammas" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle(0);

    expect(stored()).toHaveLength(1);
    expect(stored()[0]?.name).toBe("Gammas");
    expect(stored()[0]?.view).toMatchObject({
      query: "gamma",
      sort: '{"key":"company","direction":"asc"}',
      lens: "all",
      list: "next",
      minScore: "",
      facet: "",
    });
    expect(Object.values(stored()[0]?.view ?? {}).every((value) => typeof value === "string")).toBe(true);
    expect(rail().getByRole("button", { name: "Gammas" }).getAttribute("aria-current")).toBe("true");
    fireEvent.change(search(), { target: { value: "gamm" } });
    await settle(0);
    expect(rail().getByRole("button", { name: "Gammas" }).getAttribute("aria-current")).toBeNull();
    fireEvent.change(search(), { target: { value: "gamma" } });
    await settle(0);
    expect(rail().getByRole("button", { name: "Gammas" }).getAttribute("aria-current")).toBe("true");
    fireEvent.change(screen.getByRole("combobox", { name: "Order" }), { target: { value: "age:asc" } });
    await settle(0);
    expect(rail().getByRole("button", { name: "Gammas" }).getAttribute("aria-current")).toBeNull();
  });

  it("keeps a view another window saved since this one was opened", async () => {
    serve(three());
    render(<App />);
    await settle(400);
    window.localStorage.setItem(KEY, JSON.stringify([{ name: "Other window", view: OLD_PAGE_VIEW }]));
    fireEvent.change(search(), { target: { value: "beta" } });
    await settle(400);
    fireEvent.click(screen.getByRole("button", { name: /^Filter/ }));
    fireEvent.change(screen.getByLabelText("Save this view"), { target: { value: "Mine" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle(50);
    expect(stored().map((entry) => entry.name)).toEqual(["Other window", "Mine"]);
  });

  it("asks for a name first, and says so when the browser will not store it", async () => {
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.change(search(), { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("button", { name: /Filter/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByText("Name the view first.")).toBeTruthy();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("full");
    });
    fireEvent.change(screen.getByLabelText("Save this view"), { target: { value: "Betas" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await settle(0);
    expect(screen.getByText(/would not store the view/)).toBeTruthy();
    expect(rail().queryByRole("button", { name: "Betas" })).toBeNull();
  });
});

describe("deleting", () => {
  const two = [
    { name: "First", view: { ...OLD_PAGE_VIEW, query: "alpha" } },
    { name: "Second", view: { ...OLD_PAGE_VIEW, query: "beta" } },
    { name: "Third", view: { ...OLD_PAGE_VIEW, query: "gamma" } },
  ];

  it("by the Delete key, with one Undo that puts it back in its place", async () => {
    window.localStorage.setItem(KEY, JSON.stringify(two));
    serve(three());
    render(<App />);
    await settle(300);
    const second = rail().getByRole("button", { name: "Second" });
    second.focus();
    fireEvent.keyDown(second, { key: "Delete" });
    await settle(0);
    expect(stored().map((entry) => entry.name)).toEqual(["First", "Third"]);
    expect(rail().queryByRole("button", { name: "Second" })).toBeNull();
    expect(document.activeElement).not.toBe(document.body);
    expect(screen.getByText("Deleted the view Second")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Undo/ }));
    await settle(0);
    expect(stored().map((entry) => entry.name)).toEqual(["First", "Second", "Third"]);
    expect(rail().getByRole("button", { name: "Second" })).toBeTruthy();
  });

  it("by its button, and a held Delete deletes one", async () => {
    window.localStorage.setItem(KEY, JSON.stringify(two));
    serve(three());
    render(<App />);
    await settle(300);
    fireEvent.click(rail().getByRole("button", { name: "Delete the view First" }));
    await settle(0);
    expect(stored().map((entry) => entry.name)).toEqual(["Second", "Third"]);
    const second = rail().getByRole("button", { name: "Second" });
    second.focus();
    fireEvent.keyDown(second, { key: "Delete" });
    fireEvent.keyDown(rail().getByRole("button", { name: "Third" }), { key: "Delete", repeat: true });
    await settle(0);
    expect(stored().map((entry) => entry.name)).toEqual(["Third"]);
  });

  it("the Delete key on a job list deletes nothing", async () => {
    window.localStorage.setItem(KEY, JSON.stringify(two));
    serve(three());
    render(<App />);
    await settle(300);
    const list = rail().getByRole("button", { name: /^Next up/ });
    list.focus();
    fireEvent.keyDown(list, { key: "Delete" });
    await settle(0);
    expect(stored()).toHaveLength(3);
  });
});

describe("storage that is wrong", () => {
  it.each([
    ["not JSON", "{not json"],
    ["not a list", '{"name":"x"}'],
    ["entries of the wrong shape", '[{"name":1,"view":{}},{"name":"a","view":{"query":5}},null,"x"]'],
  ])("%s does not break the page", async (_label, value) => {
    window.localStorage.setItem(KEY, value);
    serve(three());
    render(<App />);
    await settle(300);
    expect(listed()).toHaveLength(3);
    expect(screen.queryByText("Your views")).toBeNull();
  });

  it("storage that throws on every read does not break the page", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation((key: string) => {
      if (key === KEY) throw new Error("denied");
      return null;
    });
    serve(three());
    render(<App />);
    await settle(300);
    expect(listed()).toHaveLength(3);
    expect(screen.queryByText("Your views")).toBeNull();
  });
});
