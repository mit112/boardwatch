import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { QueueDetail, RequirementView } from "../../api/types";
import { queueRow } from "../../test/rows";
import { ChecksPanel } from "./ChecksPanel";

const BODY =
  "About the team\n\nRequirements\n- Familiarity with AWS is useful here.\n- Applicants must be currently enrolled in an accredited degree program\n- Requires 1+ years of professional experience";

function req(over: Partial<RequirementView>): RequirementView {
  return {
    requirement: "x",
    covered: false,
    rule: "r",
    disposition: "met",
    profile_field: null,
    quote: null,
    rationale: null,
    ...over,
  };
}

/** The v4 example: one open question, one met, five skills nothing checked. */
function v4(): QueueDetail {
  const skills = ["AWS", "Terraform", "PostgreSQL", "SQL", "Kubernetes"].map((name) =>
    req({ requirement: name, rule: null, disposition: null }),
  );
  return {
    row: queueRow(),
    jd_body: BODY,
    board_target: null,
    requirements: [
      req({
        requirement: "Currently enrolled in a degree program",
        disposition: "unknown",
        quote: "currently enrolled in an accredited degree program",
      }),
      req({ requirement: "At least 1 years of total experience", quote: "1+ years of professional experience" }),
      ...skills,
    ],
  };
}

function props(detail: QueueDetail | null, over: Partial<Parameters<typeof ChecksPanel>[0]> = {}) {
  return {
    row: detail?.row ?? queueRow(),
    detail,
    activeCheck: null,
    onActiveCheck: vi.fn(),
    onShowMark: vi.fn(),
    onWrong: vi.fn(),
    ...over,
  };
}

/** Every word on screen, the way a reader counts them: each text node apart. */
function visibleWords(root: HTMLElement): number {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let words = 0;
  for (let n = walker.nextNode(); n !== null; n = walker.nextNode()) {
    words += (n.textContent ?? "").split(/\s+/).filter(Boolean).length;
  }
  return words;
}

describe("ChecksPanel", () => {
  it("shows at most 45 words at rest for the v4 job", () => {
    const { container } = render(<ChecksPanel {...props(v4())} />);
    expect(visibleWords(container)).toBeLessThanOrEqual(45);
    expect(screen.getByRole("heading", { name: "Check before you apply" })).toBeTruthy();
    expect(screen.getByText("1 to check, 1 met")).toBeTruthy();
  });

  it("opens the first open question only, and offers 'This is wrong' on an open check alone", () => {
    render(<ChecksPanel {...props(v4())} />);
    const [first, second] = screen.getAllByRole("button", { name: /^Check \d:/ });
    expect(first?.getAttribute("aria-expanded")).toBe("true");
    expect(second?.getAttribute("aria-expanded")).toBe("false");
    expect(screen.getAllByRole("button", { name: "This is wrong" })).toHaveLength(1);
    fireEvent.click(second as HTMLElement);
    expect(screen.getAllByRole("button", { name: "This is wrong" })).toHaveLength(2);
    fireEvent.click(first as HTMLElement);
    expect(screen.getAllByRole("button", { name: "This is wrong" })).toHaveLength(1);
  });

  it("lists not met, then not known, then met, whatever the numbers say", () => {
    const d = v4();
    d.requirements.unshift(req({ requirement: "Is met early", quote: "AWS", disposition: "met" }));
    d.requirements.push(req({ requirement: "Blocker late", disposition: "unmet" }));
    render(<ChecksPanel {...props(d)} />);
    const items = screen.getAllByRole("listitem").map((li) => li.getAttribute("data-check"));
    expect(items).toEqual(["4", "2", "1", "3"]);
  });

  it("says the state in words, and a met check is the only green", () => {
    render(<ChecksPanel {...props(v4())} />);
    expect(screen.getByText("Not known").className).not.toMatch(/text-ok|text-bad/);
    expect(screen.getByText("Met").className).toMatch(/text-ok/);
  });

  it("keeps the skills as one closed line and opens it on request", () => {
    render(<ChecksPanel {...props(v4())} />);
    const line = screen.getByRole("button", { name: /5 skills named in the job, not checked/ });
    expect(line.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByText(/Terraform/)).toBeNull();
    fireEvent.click(line);
    expect(screen.getByText(/AWS, Terraform, PostgreSQL, SQL, Kubernetes/)).toBeTruthy();
  });

  it("outlines on hover and on focus, and clears when it leaves", () => {
    const p = props(v4());
    render(<ChecksPanel {...p} />);
    const li = screen.getAllByRole("listitem")[0] as HTMLElement;
    fireEvent.mouseEnter(li);
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(1);
    fireEvent.mouseLeave(li);
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(null);
    fireEvent.focus(within(li).getAllByRole("button")[0] as HTMLElement);
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(1);
  });

  it("clears only when focus leaves the check, not when it moves inside it", () => {
    const p = props(v4());
    render(<ChecksPanel {...p} />);
    const li = screen.getAllByRole("listitem")[0] as HTMLElement;
    const [toggle, wrong] = within(li).getAllByRole("button");
    fireEvent.blur(toggle as HTMLElement, { relatedTarget: wrong as HTMLElement });
    expect(p.onActiveCheck).not.toHaveBeenCalledWith(null);
    fireEvent.blur(wrong as HTMLElement, { relatedTarget: document.body });
    expect(p.onActiveCheck).toHaveBeenLastCalledWith(null);
  });

  it("outlines the check that is active", () => {
    render(<ChecksPanel {...props(v4(), { activeCheck: 2 })} />);
    const [one, two] = screen.getAllByRole("listitem");
    expect(two?.className).toMatch(/outline/);
    expect(one?.className).not.toMatch(/outline-fg/);
  });

  it("jumps to the mark and reports a wrong reading", () => {
    const p = props(v4());
    render(<ChecksPanel {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "Show in text" }));
    expect(p.onShowMark).toHaveBeenCalledWith(1);
    fireEvent.click(screen.getByRole("button", { name: "This is wrong" }));
    expect(p.onWrong).toHaveBeenCalledTimes(1);
  });

  it("starts each job with its own first question open", () => {
    const { rerender } = render(<ChecksPanel {...props(v4())} />);
    fireEvent.click(screen.getAllByRole("button", { name: /^Check 1:/ })[0] as HTMLElement);
    const other = v4();
    rerender(<ChecksPanel {...props(other)} />);
    expect(screen.getAllByRole("button", { name: /^Check 1:/ })[0]?.getAttribute("aria-expanded")).toBe("true");
  });

  it("loads without claiming anything", () => {
    render(<ChecksPanel {...props(null)} />);
    expect(screen.getByRole("status").textContent).toBe("Loading");
  });
});
