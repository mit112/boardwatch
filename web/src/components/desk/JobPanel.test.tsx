import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { QueueDetail } from "../../api/types";
import { queueRow } from "../../test/rows";
import type { JobPanelProps } from "./contracts";
import { JobPanel } from "./JobPanel";

const BODY =
  "## About the team\n\nWe build **careful** software.\n\nRequirements:\n- Applicants must be currently enrolled in an accredited degree program\n- Requires 1+ years of professional experience\n- Needs 0\\-2 weeks";

function detail(body: string | null = BODY): QueueDetail {
  const req = (requirement: string, quote: string, disposition: string) => ({
    requirement,
    covered: false,
    rule: "r",
    disposition,
    profile_field: null,
    quote,
    rationale: null,
  });
  return {
    row: queueRow(),
    jd_body: body,
    board_target: null,
    requirements: [
      req("Enrolled", "currently enrolled in an accredited degree program", "unknown"),
      req("Years", "1+ years of professional experience", "met"),
    ],
  };
}

function props(over: Partial<JobPanelProps> = {}): JobPanelProps {
  return {
    row: queueRow({ title: "Associate Engineer", company: "Stone Materials", location: "St. Louis, MO", posted_days: 2, apply_url: "https://boards.greenhouse.io/x/jobs/1" }),
    detail: detail(),
    error: null,
    onRetry: vi.fn(),
    banner: null,
    recording: false,
    onAct: vi.fn(),
    more: [{ label: "Report a problem", onSelect: vi.fn() }],
    activeCheck: null,
    onActiveCheck: vi.fn(),
    ...over,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("JobPanel header and readings", () => {
  it("has the title as h1 and the four readings, each in its own word", () => {
    render(<JobPanel {...props({ row: queueRow({ verdict: "uncertain", judge_verdict: "eligible", status: "unverifiable", pdf_available: true }) })} />);
    expect(screen.getByRole("heading", { level: 1 }).className).toMatch(/text-lg/);
    const words = new Map(
      ["Requirements", "Second review", "Availability", "Résumé"].map((label) => [
        label,
        screen.getByText(label).nextElementSibling?.textContent,
      ]),
    );
    expect(Object.fromEntries(words)).toEqual({
      Requirements: "To check",
      "Second review": "No blocker found",
      Availability: "Not checked",
      Résumé: "Ready",
    });
    for (const label of words.keys()) expect(screen.getByText(label).className).toMatch(/text-xs/);
  });

  it("shows the company, place, posted time and application site", () => {
    render(<JobPanel {...props()} />);
    expect(screen.getByText("Stone Materials · St. Louis, MO · posted 2 days ago · Apply on greenhouse")).toBeTruthy();
  });

  it("shows no tick and no green in the readings", () => {
    const { container } = render(<JobPanel {...props({ row: queueRow({ verdict: "eligible", judge_verdict: "eligible" }) })} />);
    const dl = container.querySelector("dl") as HTMLElement;
    expect(dl.querySelector("svg")).toBeNull();
    expect(dl.querySelector(".text-ok")).toBeNull();
    expect(dl.textContent).not.toContain("✓");
  });
});

describe("JobPanel text", () => {
  it("shows the employer's words, with headings, a list and numbered marks", () => {
    const { container } = render(<JobPanel {...props()} />);
    expect(screen.getByRole("heading", { level: 2, name: "About the team" })).toBeTruthy();
    expect(screen.getByRole("heading", { level: 2, name: "Requirements:" })).toBeTruthy();
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
    expect(container.textContent).toContain("We build careful software.");
    expect(container.textContent).toContain("Needs 0-2 weeks");
    const marks = [...container.querySelectorAll("mark")];
    expect(marks.map((m) => [m.textContent, m.getAttribute("data-marks")])).toEqual([
      ["currently enrolled in an accredited degree program", "1"],
      ["1+ years of professional experience", "2"],
    ]);
    expect(container.querySelectorAll("sup")).toHaveLength(2);
    expect(marks[0]?.nextElementSibling?.textContent).toBe("1");
    expect(marks.every((m) => !m.hasAttribute("tabindex"))).toBe(true);
  });

  it("outlines the active mark and reports hover over a mark", () => {
    const p = props({ activeCheck: 2 });
    const { container } = render(<JobPanel {...p} />);
    const [one, two] = [...container.querySelectorAll("mark")];
    expect(two?.className).toMatch(/outline-fg/);
    expect(one?.className).not.toMatch(/outline-fg/);
    fireEvent.mouseEnter(one as Element);
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(1);
    fireEvent.mouseLeave(one as Element);
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(null);
  });

  it("says once, plainly, when no text was saved", () => {
    render(<JobPanel {...props({ detail: detail(null) })} />);
    expect(screen.getAllByText(/No text was saved for this job/)).toHaveLength(1);
  });

  it("shows at most one banner sentence", () => {
    render(<JobPanel {...props({ banner: "This job was closed on the board." })} />);
    expect(screen.getByText("This job was closed on the board.")).toBeTruthy();
  });
});

describe("JobPanel loading and error", () => {
  it("keeps the header and the actions while loading", () => {
    render(<JobPanel {...props({ detail: null })} />);
    expect(screen.getByRole("status").textContent).toBe("Loading the job");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Associate Engineer");
    expect(screen.getByRole("link", { name: /Open form/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Skip" })).toBeTruthy();
  });

  it("shows the error with a way to retry, and the actions still work", () => {
    const p = props({ detail: null, error: "The server did not answer." });
    render(<JobPanel {...p} />);
    expect(screen.getByRole("alert").textContent).toContain("The server did not answer.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(p.onRetry).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(p.onAct).toHaveBeenCalledWith("skip");
  });
});

describe("JobPanel actions", () => {
  it("opens the form as a real link that reports the click and does not call window.open", () => {
    const open = vi.spyOn(window, "open");
    const p = props();
    render(<JobPanel {...p} />);
    const link = screen.getByRole("link", { name: /Open form/ });
    expect(link.getAttribute("href")).toBe("https://boards.greenhouse.io/x/jobs/1");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toContain("noopener");
    fireEvent.click(link);
    expect(p.onAct).toHaveBeenCalledWith("open-form");
    expect(open).not.toHaveBeenCalled();
  });

  it("offers no link for an unsafe address", () => {
    render(<JobPanel {...props({ row: queueRow({ apply_url: "javascript:alert(1)" }) })} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByRole("button", { name: "Open form" }).getAttribute("aria-disabled")).toBe("true");
  });

  it("records and skips through onAct, and puts the rest under More", () => {
    const p = props();
    render(<JobPanel {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "Record application" }));
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(p.onAct).toHaveBeenNthCalledWith(1, "record");
    expect(p.onAct).toHaveBeenNthCalledWith(2, "skip");
    expect(screen.queryByRole("menuitem")).toBeNull();
    const more = screen.getByRole("button", { name: "More" });
    expect(more.getAttribute("aria-haspopup")).toBe("menu");
    fireEvent.click(more);
    expect(more.getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(screen.getByRole("menuitem", { name: "Report a problem" }));
    expect(p.more[0]?.onSelect).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement).toBe(more);
  });

  it("closes the menu on Escape and returns focus to More", () => {
    render(<JobPanel {...props()} />);
    const more = screen.getByRole("button", { name: "More" });
    fireEvent.click(more);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement).toBe(more);
  });

  it("while a write is unanswered keeps the buttons focusable but does not repeat the write", () => {
    const p = props({ recording: true });
    render(<JobPanel {...p} />);
    const record = screen.getByRole("button", { name: "Recording…" });
    expect(record.hasAttribute("disabled")).toBe(false);
    fireEvent.click(record);
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(p.onAct).not.toHaveBeenCalled();
  });

  it("pins the actions outside the scrolling text", () => {
    const { container } = render(<JobPanel {...props()} />);
    const group = screen.getByRole("group", { name: "Actions" });
    const scroller = container.querySelector(".overflow-auto") as HTMLElement;
    expect(scroller.contains(group)).toBe(false);
    expect(group.className).toMatch(/flex-none/);
  });
});
