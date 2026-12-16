import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";

import { type Col, DataTable } from "../components/PanelParts";

interface Row {
  name: string;
  kind: string;
  seen: number | null;
}

const COLS: Col<Row>[] = [
  { head: "Name", row: true, cell: (r) => r.name },
  { head: "Kind", same: (r) => r.kind, cell: (r) => r.kind },
  { head: "Seen", num: true, same: (r) => r.seen, cell: (r) => (r.seen === null ? "Not measured" : String(r.seen)) },
];

const rows = (n: number, over: Partial<Row> = {}): Row[] =>
  Array.from({ length: n }, (_, i) => ({ name: `row-${String(i + 1)}`, kind: "same", seen: i, ...over }));

it("draws ten rows and the rest on request", () => {
  render(<DataTable label="T" rows={rows(25)} cols={COLS} rowKey={(r) => r.name} />);
  expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(11);
  fireEvent.click(screen.getByRole("button", { name: "Show all 25" }));
  expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(26);
});

it("leaves out a column that says the same on every row, and keeps one that varies", () => {
  render(<DataTable label="T" rows={rows(3)} cols={COLS} rowKey={(r) => r.name} />);
  const heads = screen.getAllByRole("columnheader").map((h) => h.textContent);
  expect(heads).toEqual(["Name", "Seen"]);
});

it("keeps a column that is not measured on every row and says so, never 0", () => {
  render(<DataTable label="T" rows={rows(3, { seen: null })} cols={COLS} rowKey={(r) => r.name} />);
  expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toContain("Seen");
  expect(screen.getAllByText("Not measured")).toHaveLength(3);
});

it("draws nothing when no column but the first has anything to say", () => {
  const { container } = render(
    <DataTable label="T" rows={rows(3, { seen: 5 })} cols={COLS} rowKey={(r) => r.name} />,
  );
  expect(container.textContent).toBe("");
});
