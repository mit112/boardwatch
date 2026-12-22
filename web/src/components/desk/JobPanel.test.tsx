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
    noText: "No text was saved for this job.",
    actions: [
      { label: "This is wrong", primary: true, onSelect: vi.fn() },
      { label: "Open form", href: "https://boards.greenhouse.io/x/jobs/1" },
      { label: "Copy", busy: true, onSelect: vi.fn() },
      { label: "Preview résumé", onSelect: vi.fn() },
    ],
    activeCheck: null,
    onActiveCheck: vi.fn(),
    ...over,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("JobPanel header", () => {
  it("shows the company, place, posted time and application site", () => {
    render(<JobPanel {...props()} />);
    expect(screen.getByText("Stone Materials · St. Louis, MO · posted 2 days ago · Apply on greenhouse")).toBeTruthy();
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
});

describe("JobPanel loading and error", () => {
  it("keeps the header and the actions while loading", () => {
    render(<JobPanel {...props({ detail: null })} />);
    expect(screen.getByRole("status").textContent).toBe("Loading the job");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Associate Engineer");
    expect(screen.getByRole("link", { name: /Open form/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: "This is wrong" })).toBeTruthy();
  });

  it("shows the error with a way to retry, and the actions still work", () => {
    const p = props({ detail: null, error: "The server did not answer." });
    render(<JobPanel {...p} />);
    expect(screen.getByRole("alert").textContent).toContain("The server did not answer.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(p.onRetry).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "This is wrong" }));
    expect(p.actions[0]?.onSelect).toHaveBeenCalledTimes(1);
  });
});

describe("JobPanel actions", () => {
  it("draws a link as a real one, and a busy act as a button that does nothing", () => {
    const p = props();
    render(<JobPanel {...p} />);
    const link = screen.getByRole("link", { name: /Open form/ });
    expect(link.getAttribute("href")).toBe("https://boards.greenhouse.io/x/jobs/1");
    expect(link.getAttribute("rel")).toContain("noopener");
    const busy = screen.getByRole("button", { name: "Copy" });
    expect(busy.hasAttribute("disabled")).toBe(false);
    fireEvent.click(busy);
    expect(p.actions[2]?.onSelect).not.toHaveBeenCalled();
  });

  it("puts what is past the first three under More, and gives the focus back to it", () => {
    const p = props();
    render(<JobPanel {...p} />);
    expect(screen.queryByRole("menuitem")).toBeNull();
    const more = screen.getByRole("button", { name: "More" });
    fireEvent.click(more);
    expect(more.getAttribute("aria-expanded")).toBe("true");
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement).toBe(more);
    fireEvent.click(more);
    fireEvent.click(screen.getByRole("menuitem", { name: "Preview résumé" }));
    expect(p.actions[3]?.onSelect).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(more);
  });

  it("pins the actions outside the scrolling text", () => {
    const { container } = render(<JobPanel {...props()} />);
    const group = screen.getByRole("group", { name: "Actions" });
    expect((container.querySelector(".overflow-auto") as HTMLElement).contains(group)).toBe(false);
  });
});
