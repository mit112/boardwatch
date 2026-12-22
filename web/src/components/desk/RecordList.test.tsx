import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../../api/types";
import { queueRow } from "../../test/rows";
import { PAGE_SIZE, RecordList, type ListItem } from "./RecordList";

const make = (n: number, from = 1): QueueRow[] =>
  Array.from({ length: n }, (_, i) =>
    queueRow({ posting_id: from + i, title: `Job number ${String(from + i)}` }),
  );

const plain = (row: QueueRow): ListItem => ({ id: row.posting_id, title: row.title, meta: row.company, when: "", fact: null });

interface Spies {
  onSelect: (row: QueueRow) => void;
  onEnter: (row: QueueRow) => void;
}

function Harness({
  rows,
  initial,
  spies,
  itemOf = plain,
}: {
  rows: QueueRow[];
  initial?: number | null;
  spies: Spies;
  itemOf?: (row: QueueRow) => ListItem;
}) {
  const [selected, setSelected] = useState<number | null>(initial ?? rows[0]?.posting_id ?? null);
  return (
    <RecordList
      label="Next up"
      rows={rows}
      itemOf={itemOf}
      selectedId={selected}
      onSelect={(row) => {
        spies.onSelect(row);
        setSelected(row.posting_id);
      }}
      onEnter={spies.onEnter}
      toolbar={<input aria-label="Search" />}
      empty="No jobs here."
    />
  );
}

const spies = (): Spies => ({ onSelect: vi.fn(), onEnter: vi.fn() });
const option = (id: number) => document.querySelector<HTMLElement>(`[data-row-id="${String(id)}"]`);
const press = (el: HTMLElement | null, key: string, init: KeyboardEventInit = {}) => {
  if (el === null) throw new Error("no row");
  el.focus();
  fireEvent.keyDown(el, { key, ...init });
};

describe("RecordList paging", () => {
  it("keeps 50 rows in the DOM and states the true position of each", () => {
    render(<Harness rows={make(2018)} spies={spies()} />);
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(PAGE_SIZE);
    expect(options[0]?.getAttribute("aria-posinset")).toBe("1");
    expect(options[49]?.getAttribute("aria-posinset")).toBe("50");
    expect(options.every((o) => o.getAttribute("aria-setsize") === "2018")).toBe(true);
    expect(screen.getByText("1–50 of 2,018")).toBeTruthy();
  });

  it("pages with Next and Previous and keeps the buttons focusable at the ends", () => {
    render(<Harness rows={make(120)} spies={spies()} />);
    const prev = screen.getByRole("button", { name: "Previous" });
    expect(prev.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(prev);
    expect(screen.getByText("1–50 of 120")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("51–100 of 120")).toBeTruthy();
    expect(screen.getAllByRole("option")[0]?.getAttribute("aria-posinset")).toBe("51");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("101–120 of 120")).toBeTruthy();
    expect(screen.getAllByRole("option")).toHaveLength(20);
    expect(screen.getByRole("button", { name: "Next" }).getAttribute("aria-disabled")).toBe("true");
  });
});

describe("RecordList keyboard", () => {
  it("has one tab stop: the selected row", () => {
    render(<Harness rows={make(10)} initial={4} spies={spies()} />);
    const stops = screen.getAllByRole("option").filter((o) => o.tabIndex === 0);
    expect(stops.map((o) => o.dataset["rowId"])).toEqual(["4"]);
  });

  it("falls back to the first row of the page when the selection is on another page", () => {
    render(<Harness rows={make(120)} initial={null} spies={spies()} />);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const stops = screen.getAllByRole("option").filter((o) => o.tabIndex === 0);
    expect(stops.map((o) => o.dataset["rowId"])).toEqual(["51"]);
  });

  it("moves the selection and focus with ArrowDown, ArrowUp, j and k", () => {
    const s = spies();
    render(<Harness rows={make(10)} spies={s} />);
    press(option(1), "ArrowDown");
    expect(document.activeElement).toBe(option(2));
    expect(s.onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ posting_id: 2 }));
    press(option(2), "j");
    expect(document.activeElement).toBe(option(3));
    press(option(3), "k");
    expect(document.activeElement).toBe(option(2));
    press(option(2), "ArrowUp");
    expect(document.activeElement).toBe(option(1));
    expect(option(1)?.getAttribute("aria-selected")).toBe("true");
    press(option(1), "ArrowUp");
    expect(document.activeElement).toBe(option(1));
  });

  it("crosses pages in both directions", () => {
    const s = spies();
    render(<Harness rows={make(120)} spies={s} />);
    press(option(50), "ArrowDown");
    expect(screen.getByText("51–100 of 120")).toBeTruthy();
    expect(document.activeElement).toBe(option(51));
    expect(s.onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ posting_id: 51 }));
    press(option(51), "k");
    expect(screen.getByText("1–50 of 120")).toBeTruthy();
    expect(document.activeElement).toBe(option(50));
  });

  it("pages and focuses by itself when the parent does not move the selection", () => {
    const rows = make(120);
    render(
      <RecordList
        label="Next up"
        rows={rows}
        itemOf={plain}
        selectedId={1}
        onSelect={() => undefined}
        onEnter={() => undefined}
        toolbar={null}
        empty="none"
      />,
    );
    press(option(50), "ArrowDown");
    expect(screen.getByText("51–100 of 120")).toBeTruthy();
    expect(document.activeElement).toBe(option(51));
  });

  it("jumps with Home and End across pages", () => {
    render(<Harness rows={make(120)} spies={spies()} />);
    press(option(3), "End");
    expect(screen.getByText("101–120 of 120")).toBeTruthy();
    expect(document.activeElement).toBe(option(120));
    press(option(120), "Home");
    expect(screen.getByText("1–50 of 120")).toBeTruthy();
    expect(document.activeElement).toBe(option(1));
  });

  it("Enter calls onEnter for the focused row, not on auto-repeat", () => {
    const s = spies();
    render(<Harness rows={make(5)} spies={s} />);
    press(option(3), "Enter");
    expect(s.onEnter).toHaveBeenCalledTimes(1);
    expect(s.onEnter).toHaveBeenCalledWith(expect.objectContaining({ posting_id: 3 }));
    press(option(3), "Enter", { repeat: true });
    expect(s.onEnter).toHaveBeenCalledTimes(1);
  });

  it("a key with a modifier moves nothing", () => {
    const s = spies();
    render(<Harness rows={make(5)} spies={s} />);
    press(option(2), "j", { metaKey: true });
    expect(s.onSelect).not.toHaveBeenCalled();
  });

  it("ignores keys typed in a field, including one inside the list", () => {
    const s = spies();
    render(<Harness rows={make(5)} spies={s} />);
    const search = screen.getByLabelText("Search");
    search.focus();
    for (const key of ["a", "s", "j", "Enter"]) fireEvent.keyDown(search, { key });
    // A field that sits in a row: the target is the field, not the row.
    const row = option(2);
    const inner = document.createElement("input");
    inner.dataset["rowId"] = "2";
    row?.appendChild(inner);
    for (const key of ["a", "s", "j", "Enter"]) fireEvent.keyDown(inner, { key });
    expect(s.onEnter).not.toHaveBeenCalled();
    expect(s.onSelect).not.toHaveBeenCalled();
  });
});

describe("RecordList focus when rows change", () => {
  const body = (el: Element | null) => el === null || el === document.body;

  it("keeps focus on the selected job by id when rows reorder", () => {
    const s = spies();
    const rows = make(6);
    const { rerender } = render(<Harness rows={rows} initial={3} spies={s} />);
    option(3)?.focus();
    rerender(<Harness rows={[...rows].reverse()} initial={3} spies={s} />);
    expect(document.activeElement).toBe(option(3));
  });

  it("moves to the next row when the selected job is gone, and selects it", () => {
    const s = spies();
    const rows = make(6);
    const { rerender } = render(<Harness rows={rows} initial={3} spies={s} />);
    option(3)?.focus();
    rerender(<Harness rows={rows.filter((r) => r.posting_id !== 3)} initial={3} spies={s} />);
    expect(document.activeElement).toBe(option(4));
    expect(s.onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ posting_id: 4 }));
  });

  it("moves to the previous row when the last job is gone", () => {
    const s = spies();
    const rows = make(4);
    const { rerender } = render(<Harness rows={rows} initial={4} spies={s} />);
    option(4)?.focus();
    rerender(<Harness rows={rows.slice(0, 3)} initial={4} spies={s} />);
    expect(document.activeElement).toBe(option(3));
    expect(body(document.activeElement)).toBe(false);
  });

  it("follows the job to its page", () => {
    const s = spies();
    const rows = make(120);
    const { rerender } = render(<Harness rows={rows} initial={10} spies={s} />);
    option(10)?.focus();
    rerender(<Harness rows={[...make(60, 1000), ...rows]} initial={10} spies={s} />);
    expect(screen.getByText("51–100 of 180")).toBeTruthy();
    expect(document.activeElement).toBe(option(10));
  });

  it("does not take focus from the search box when rows change", () => {
    const s = spies();
    const rows = make(6);
    const { rerender } = render(<Harness rows={rows} initial={3} spies={s} />);
    option(3)?.focus();
    const search = screen.getByLabelText("Search");
    search.focus();
    rerender(<Harness rows={rows.slice(1)} initial={3} spies={s} />);
    expect(document.activeElement).toBe(search);
  });

  it("lands on the first row when every row is replaced", () => {
    const s = spies();
    const { rerender } = render(<Harness rows={make(3)} initial={2} spies={s} />);
    option(2)?.focus();
    rerender(<Harness rows={make(3, 500)} initial={2} spies={s} />);
    expect(document.activeElement).toBe(option(500));
  });

  it("does not move focus when it was not in the list", () => {
    const s = spies();
    const rows = make(6);
    const { rerender } = render(<Harness rows={rows} initial={3} spies={s} />);
    rerender(<Harness rows={rows.slice(1)} initial={3} spies={s} />);
    expect(s.onSelect).not.toHaveBeenCalled();
  });
});

describe("RecordList content", () => {
  it("names a row by its full title and shows company, place, age and fact", () => {
    const long = "A".repeat(200);
    const rows = [queueRow({ posting_id: 1, title: long, company: "Kite", location: "Boston, MA", posted_days: 2 })];
    render(
      <Harness
        rows={rows}
        spies={spies()}
        itemOf={(entry) => ({
          id: 1, title: entry.title, meta: "Kite · Boston, MA", when: "2d", fact: { text: "Follow up today", tone: "plain" },
        })}
      />,
    );
    const row = screen.getByRole("option", { name: long });
    expect(within(row).getByText("2d")).toBeTruthy();
    expect(within(row).getByText("Kite · Boston, MA")).toBeTruthy();
    expect(within(row).getByText("Follow up today")).toBeTruthy();
    expect(within(row).getByTitle(long).className).toContain("truncate");
  });

  it("shows the empty sentence and no pager", () => {
    render(<Harness rows={[]} spies={spies()} />);
    expect(screen.getByText("No jobs here.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
  });
});
