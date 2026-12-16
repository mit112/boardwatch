import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getGaps: vi.fn() }));

import { getGaps } from "../api/client";
import { GapsPanel } from "../components/GapsPanel";
import type { GapTerm, Gaps } from "../api/types";

const term = (over: Partial<GapTerm>): GapTerm => ({
  term: "Kubernetes",
  bucket: "gap",
  leads: 12,
  share: 0.6,
  lanes: ["apply", "review"],
  sources: { body: 12 },
  examples: [101],
  ...over,
});

const KUBE = term({});
const RUST = term({ term: "Rust", bucket: "mentioned", leads: 3, share: 0.15, lanes: ["closed"], examples: [] });
const GO = term({ term: "Go", leads: 1, share: 0.05, lanes: ["apply"], examples: [] });

const DATA: Gaps = {
  window_days: 30,
  since: "2026-08-01T00:00:00",
  lane: "all",
  problem: null,
  leads: 23,
  lanes: { apply: 15, review: 6, closed: 2 },
  measured: 20,
  no_requirements: 3,
  unmeasured: 0,
  have_terms: 4,
  terms: [KUBE, RUST, GO],
  postings: [
    { posting_id: 101, title: "Platform Engineer", company: "Birch", url: "https://boards.test/101" },
  ],
  comparison: {
    since: "2026-07-02T00:00:00",
    leads: 19,
    measured: 18,
    comparable: true,
    rising: [
      { term: "Kubernetes", bucket: "gap", leads: 12, share: 0.6, previous_leads: 2, previous_share: 2 / 18 },
    ],
  },
};

/** The panel once a window has drawn; the loading line sits in the same region. */
async function loaded(): Promise<HTMLElement> {
  await waitFor(() => {
    expect(screen.queryByText(/Loading skill gaps/)).toBeNull();
  });
  return screen.getByRole("region", { name: "Skill gaps" });
}

const termNames = (section: HTMLElement): string[] =>
  within(section)
    .getAllByRole("rowheader")
    .map((cell) => cell.textContent ?? "");

it("prints the population, the no-requirements count and a row per term with its bucket in words", async () => {
  vi.mocked(getGaps).mockResolvedValue(DATA);
  render(<GapsPanel />);
  const section = await loaded();
  expect(getGaps).toHaveBeenCalledWith(30);
  expect(section.textContent).toContain(
    "23 jobs delivered in the last 30 days.",
  );
  expect(section.textContent).toContain("15 are on the apply list, 6 in review and 2 closed. Ineligible jobs are left out.");
  expect(section.textContent).toContain("No recognizable requirements: 3");
  expect(section.textContent).toContain("Your bullets and skill groups already claim 4 of the terms asked for");
  expect(within(section).getByRole("row", { name: /^Kubernetes/ }).textContent).toBe(
    "Kubernetes1260%apply, reviewNot on it1 example",
  );
  expect(within(section).getByRole("row", { name: /^Rust/ }).textContent).toBe(
    "Rust315%closedOn it, not as a skillNone",
  );
  // The examples are not drawn until the row is opened.
  expect(within(section).queryByRole("link", { name: /Platform Engineer at Birch/ })).toBeNull();
  fireEvent.click(within(section).getByRole("button", { name: "Examples for Kubernetes" }));
  const link = within(section).getByRole("link", { name: /Platform Engineer at Birch/ });
  expect(link.getAttribute("href")).toBe("https://boards.test/101");
  expect(link.getAttribute("target")).toBe("_blank");
  expect(link.getAttribute("rel")).toBe("noopener noreferrer");
});

it("hides terms under 10% until asked, as the command does", async () => {
  vi.mocked(getGaps).mockResolvedValue(DATA);
  render(<GapsPanel />);
  const section = await loaded();
  expect(termNames(section)).toEqual(["Kubernetes", "Rust"]);
  fireEvent.click(within(section).getByRole("checkbox", { name: /fewer than 10%/ }));
  expect(termNames(section)).toEqual(["Kubernetes", "Rust", "Go"]);
});

it("sorts by a header and says which way in aria-sort", async () => {
  vi.mocked(getGaps).mockResolvedValue(DATA);
  render(<GapsPanel />);
  const section = await loaded();
  const header = (name: string) => within(section).getByRole("columnheader", { name: new RegExp(`^${name}`) });
  expect(header("Jobs").getAttribute("aria-sort")).toBe("descending");
  expect(header("Term").getAttribute("aria-sort")).toBe("none");
  fireEvent.click(within(header("Term")).getByRole("button"));
  expect(header("Term").getAttribute("aria-sort")).toBe("ascending");
  expect(header("Jobs").getAttribute("aria-sort")).toBe("none");
  expect(termNames(section)).toEqual(["Kubernetes", "Rust"]);
  fireEvent.click(within(header("Term")).getByRole("button"));
  expect(header("Term").getAttribute("aria-sort")).toBe("descending");
  expect(termNames(section)).toEqual(["Rust", "Kubernetes"]);
});

it("names a rising term with both shares and both counts", async () => {
  vi.mocked(getGaps).mockResolvedValue(DATA);
  render(<GapsPanel />);
  const section = await loaded();
  const rising = within(section).getByRole("list", { name: "Rising terms" });
  expect(rising.textContent).toBe("Kubernetes: 11% → 60% (2 of 18 → 12 of 20 jobs), not on your résumé");
});

it("says no term rose when none did", async () => {
  vi.mocked(getGaps).mockResolvedValue({ ...DATA, comparison: { ...DATA.comparison, rising: [] } });
  render(<GapsPanel />);
  const section = await loaded();
  expect(section.textContent).toContain("No term's share rose by 10 points or more since the previous 30 days.");
});

it("prints both counts and too few leads to compare when a window is thin", async () => {
  vi.mocked(getGaps).mockResolvedValue({
    ...DATA,
    comparison: { ...DATA.comparison, measured: 9, comparable: false, rising: [] },
  });
  render(<GapsPanel />);
  const section = await loaded();
  expect(within(section).queryByRole("list", { name: "Rising terms" })).toBeNull();
  expect(section.textContent).toContain(
    "These 30 days: 20 jobs that named a term; the previous 30 days: 9. Too few jobs to compare: each window needs 10.",
  );
});

it("names a missing résumé instead of drawing an all-gap table", async () => {
  vi.mocked(getGaps).mockResolvedValue({ ...DATA, problem: "no_resume", terms: [], measured: 0 });
  render(<GapsPanel />);
  const section = await loaded();
  expect(section.textContent).toContain("There is no readable master résumé");
  expect(within(section).queryByRole("table")).toBeNull();
});

it("says so when nothing was delivered in the window", async () => {
  vi.mocked(getGaps).mockResolvedValue({
    ...DATA,
    leads: 0,
    lanes: { apply: 0, review: 0, closed: 0 },
    measured: 0,
    no_requirements: 0,
    terms: [],
    comparison: { ...DATA.comparison, measured: 0, comparable: false, rising: [] },
  });
  render(<GapsPanel />);
  const section = await loaded();
  expect(section.textContent).toContain("No job was delivered in the last 30 days.");
  expect(within(section).queryByRole("table")).toBeNull();
});

it("asks for the chosen window and keeps the picker while it loads", async () => {
  vi.mocked(getGaps).mockResolvedValue(DATA);
  render(<GapsPanel />);
  const section = await loaded();
  vi.mocked(getGaps).mockReturnValue(new Promise(() => undefined));
  const picker = within(section).getByRole("combobox", { name: "Window" });
  fireEvent.change(picker, { target: { value: "7" } });
  await waitFor(() => {
    expect(getGaps).toHaveBeenLastCalledWith(7);
  });
  expect(screen.getByText(/Loading skill gaps for the last 7 days/)).toBeDefined();
  expect(within(section).getByRole("combobox", { name: "Window" })).toBe(picker);
});

it("says so when the window cannot be loaded", async () => {
  vi.mocked(getGaps).mockRejectedValue(new Error("503"));
  render(<GapsPanel />);
  await waitFor(() => {
    expect(screen.getByText("Skill gaps could not be loaded.")).toBeDefined();
  });
});
