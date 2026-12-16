import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Answers } from "../api/types";
import { ApplyKitPanel, type ApplyKitHandle } from "../components/desk/ApplyKitPanel";
import type { ApplyKitPanelProps } from "../components/desk/contracts";
import { kitAnswerList, numberKeyAnswers } from "../lib/applyKit";
import { queueRow } from "../test/rows";

vi.mock("../api/client", () => ({ openPdf: vi.fn(() => Promise.resolve()) }));

/* Invented, and shaped like the design's example: eight short details, four questions. */
const ANSWERS: Answers = {
  identity: {
    full_name: "Jordan Meyer",
    email: "jordan.meyer.with.a.very.long.name@example.com",
    phone: "+1 555 014 2200",
    city: "Boston, MA",
    linkedin: "linkedin.com/in/jordanmeyer",
    github: "github.com/jordanmeyer",
    portfolio: "jordanmeyer.example.com",
    fax: null,
  },
  work_auth: {},
  education: [{ degree: "BSc Computer Science, 2024" }],
  questions: [
    { q: "Authorized to work in the United States?", a: "Yes" },
    { q: "Need sponsorship, now or later?", a: "Yes", note: "NOTE-NEVER-COPIED" },
    { q: "When can you start?", a: "Two weeks" },
    {
      q: "Why this company?",
      a: "A long answer that certainly does not fit on the line of its question and so wraps under it.",
    },
  ],
};

function props(over: Partial<ApplyKitPanelProps> = {}): ApplyKitPanelProps {
  return {
    row: queueRow({ pdf_uri: "file:///queue/tailored-922.pdf" }),
    answers: ANSWERS,
    answersError: null,
    canReveal: true,
    onReveal: vi.fn(),
    onCopied: vi.fn(),
    onCopyFailed: vi.fn(),
    askSent: false,
    recording: false,
    onSent: vi.fn(),
    onNotSent: vi.fn(),
    ...over,
  };
}

let written: string[];
beforeEach(() => {
  written = [];
  Object.assign(navigator, {
    clipboard: {
      writeText: vi.fn((value: string) => {
        written.push(value);
        return Promise.resolve();
      }),
    },
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const click = async (el: HTMLElement) => {
  await act(async () => {
    fireEvent.click(el);
    await Promise.resolve();
  });
};

describe("ApplyKitPanel", () => {
  it("copies the whole answer and never the note", async () => {
    render(<ApplyKitPanel {...props()} />);
    await click(screen.getByRole("button", { name: /^Copy Need sponsorship/ }));
    expect(written).toEqual(["Yes"]);
    expect(screen.getByText(/NOTE-NEVER-COPIED/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /^Copy Need sponsorship/ }).textContent).not.toMatch(
      /NOTE-NEVER-COPIED/,
    );
  });

  it("folds unset fields behind one closed line and does not copy them", () => {
    const { container } = render(<ApplyKitPanel {...props()} />);
    expect(screen.getByText("1 not set")).toBeTruthy();
    expect(container.querySelector("details")?.hasAttribute("open")).toBe(false);
    expect(kitAnswerList(ANSWERS).some((a) => a.label === "Fax")).toBe(false);
  });

  it("says Copied in place, announces politely, and reports the label", async () => {
    const p = props();
    render(<ApplyKitPanel {...p} />);
    await click(screen.getByRole("button", { name: "Copy Email: " + String(ANSWERS.identity.email) }));
    expect(p.onCopied).toHaveBeenCalledWith("Email");
    expect(screen.getByRole("status").textContent).toBe("Copied Email");
    expect(screen.getByRole("status").getAttribute("aria-live")).toBe("polite");
    expect(
      within(screen.getByRole("button", { name: /^Copy Email/ })).getByText("Copied"),
    ).toBeTruthy();
  });

  it("does not say Copied when the clipboard fails", async () => {
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
    });
    const p = props();
    render(<ApplyKitPanel {...p} />);
    await click(screen.getByRole("button", { name: /^Copy City/ }));
    expect(p.onCopyFailed).toHaveBeenCalledTimes(1);
    expect(p.onCopied).not.toHaveBeenCalled();
    expect(screen.queryByText("Copied")).toBeNull();
  });

  it("keeps long values whole: full value as name and title, one line", () => {
    render(<ApplyKitPanel {...props()} />);
    const email = String(ANSWERS.identity.email);
    const button = screen.getByRole("button", { name: `Copy Email: ${email}` });
    expect(button.getAttribute("title")).toContain(email);
    expect(button.querySelector(".truncate")?.textContent).toBe(email);
  });

  it("copies the real path, and offers Show in folder only when it can", async () => {
    const view = render(<ApplyKitPanel {...props()} />);
    await click(screen.getByRole("button", { name: "Copy path" }));
    expect(written).toEqual(["/queue/tailored-922.pdf"]);
    expect(screen.getByRole("button", { name: "Show in folder" })).toBeTruthy();
    view.rerender(<ApplyKitPanel {...props({ canReveal: false })} />);
    expect(screen.queryByRole("button", { name: "Show in folder" })).toBeNull();
  });

  it("says so when there is no résumé", () => {
    render(<ApplyKitPanel {...props({ row: queueRow({ pdf_uri: null }) })} />);
    expect(screen.getByText("No résumé yet")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Preview" })).toBeNull();
  });

  it("asks Did you send it only when askSent, and never claims it landed", async () => {
    const p = props({ askSent: true });
    const view = render(<ApplyKitPanel {...p} />);
    await click(screen.getByRole("button", { name: "Yes, record it" }));
    expect(p.onSent).toHaveBeenCalledTimes(1);
    await click(screen.getByRole("button", { name: "Not yet" }));
    expect(p.onNotSent).toHaveBeenCalledTimes(1);
    view.rerender(<ApplyKitPanel {...p} recording />);
    const busy = screen.getByRole("button", { name: "Recording…" });
    await click(busy);
    expect(p.onSent).toHaveBeenCalledTimes(1);
    view.rerender(<ApplyKitPanel {...props()} />);
    expect(screen.queryByText("Did you send it?")).toBeNull();
  });

  it("copies answer N through the handle, only for 1 to 9", async () => {
    const ref = createRef<ApplyKitHandle>();
    render(<ApplyKitPanel {...props()} ref={ref} />);
    const list = kitAnswerList(ANSWERS);
    await act(async () => {
      ref.current?.copyNth(2);
      ref.current?.copyNth(0);
      ref.current?.copyNth(10);
      await Promise.resolve();
    });
    expect(written).toEqual([list[1]?.value]);
    expect(numberKeyAnswers(ANSWERS)).toHaveLength(9);
  });

  it("stays under 75 words at rest", () => {
    const { container } = render(<ApplyKitPanel {...props()} />);
    const words = (container.textContent ?? "").replace(/([a-z])([A-Z])/g, "$1 $2").split(/\s+/).filter(Boolean);
    expect(words.length).toBeLessThanOrEqual(75);
  });
});
