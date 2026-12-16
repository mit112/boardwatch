import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { jobViews } from "../../lib/jobViews";
import { queueResponse, queueRow } from "../../test/rows";
import { JobRail } from "./JobRail";

const views = () =>
  jobViews({
    ...queueResponse([queueRow(), queueRow()], [queueRow({ review_reason: "unevaluated" })]),
    manual: [queueRow()],
  });

describe("JobRail", () => {
  it("is a nav with two labelled groups and right-aligned counts", () => {
    render(<JobRail views={views()} current="next" onSelect={() => undefined} />);
    const nav = screen.getByRole("navigation", { name: "Job lists" });
    expect(within(nav).getByRole("heading", { name: "To apply" })).toBeTruthy();
    expect(within(nav).getByRole("heading", { name: "Kept apart" })).toBeTruthy();
    const next = within(nav).getByRole("button", { name: /Next up/ });
    expect(within(next).getByText("2").className).toContain("tabular-nums");
    expect(within(nav).getByRole("button", { name: /Set aside/ }).textContent).toContain("1");
  });

  it("marks only the current list with aria-current and the 4 px bar", () => {
    render(<JobRail views={views()} current="hand" onSelect={() => undefined} />);
    const current = screen.getAllByRole("button").filter((b) => b.getAttribute("aria-current") === "true");
    expect(current.map((b) => b.dataset["view"])).toEqual(["hand"]);
    expect(current[0]?.className).toContain("border-l-4");
    expect(current[0]?.className).toContain("bg-surface-3");
    expect(current[0]?.className).not.toContain("bg-surface ");
  });

  it("has one tab stop and arrows move focus inside it", () => {
    const onSelect = vi.fn();
    render(<JobRail views={views()} current="auto" onSelect={onSelect} />);
    const stops = screen.getAllByRole("button").filter((b) => b.tabIndex === 0);
    expect(stops.map((b) => b.dataset["view"])).toEqual(["auto"]);
    stops[0]?.focus();
    fireEvent.keyDown(stops[0] as HTMLElement, { key: "ArrowDown" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("due");
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "ArrowDown" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("senior");
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "End" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("aside");
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "ArrowDown" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("aside");
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "Home" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("next");
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "ArrowUp" });
    expect(document.activeElement?.getAttribute("data-view")).toBe("next");
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("selects a list on click", () => {
    const onSelect = vi.fn();
    render(<JobRail views={views()} current="next" onSelect={onSelect} />);
    fireEvent.click(screen.getByRole("button", { name: /Senior roles/ }));
    expect(onSelect).toHaveBeenCalledWith("senior");
  });
});
