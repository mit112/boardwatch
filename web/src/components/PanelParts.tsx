import type { ReactNode } from "react";
import { useState } from "react";

/*
 * Small parts the panels of Runs and Applied share, so every table and caveat reads the same:
 * 12 px headers, numbers on the right, 40 px rows with a rule between them, 24 px between columns,
 * ten rows at rest, and a caveat kept in a closed disclosure rather than deleted.
 */

export const NOT_MEASURED = "Not measured";

/** A raw identifier in plain words: first capital, spaces. The raw name goes in `title`. */
export function plain(raw: string): string {
  const text = raw.replaceAll("_", " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export const THEAD = "px-3 py-2 text-xs font-normal text-fg-3";

/** The quiet sentence under a title. */
export function Lead({ children }: { children: ReactNode }) {
  return <p className="text-sm text-fg-2">{children}</p>;
}

/** A closed disclosure for what is counted and what is left out. */
export function Explain({ children }: { children: ReactNode }) {
  return (
    <details className="group text-sm">
      <summary className="flex min-h-8 w-fit cursor-pointer items-center gap-2 rounded-sm text-sm text-fg-2 hover:text-fg">
        <span aria-hidden="true" className="text-fg-3 transition-transform group-open:rotate-90">
          ›
        </span>
        How this is counted
      </summary>
      <div className="flex max-w-[75ch] flex-col gap-2 pt-1 text-sm text-fg-2">{children}</div>
    </details>
  );
}

/** One part of a panel that has several, divided from the one above by a rule. */
export function Part({
  title,
  end,
  label,
  children,
}: {
  title?: string;
  end?: ReactNode;
  /** Names the part as a region. */
  label?: string;
  children: ReactNode;
}) {
  return (
    <section {...(label === undefined ? {} : { "aria-label": label })} className="flex flex-col gap-4 border-t border-divider pt-6 first:border-t-0 first:pt-0">
      {title === undefined ? null : (
        <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
          <h3 className="text-sm font-semibold text-fg">{title}</h3>
          {end}
        </div>
      )}
      {children}
    </section>
  );
}

export const BUTTON =
  "h-8 w-fit rounded-sm border border-control px-3 text-sm text-fg hover:bg-surface-3";

/** Rows shown at rest. The rest is one button away. */
export const AT_REST = 10;

/** The first `limit` of a list, and the button for the rest. */
export function useAtRest<T>(items: readonly T[], limit = AT_REST): { shown: readonly T[]; more: ReactNode } {
  const [all, setAll] = useState(false);
  return {
    shown: all ? items : items.slice(0, limit),
    more:
      items.length <= limit ? null : (
        <button
          type="button"
          aria-expanded={all}
          onClick={() => {
            setAll((was) => !was);
          }}
          className={BUTTON}
        >
          {all ? "Show fewer" : `Show all ${items.length.toLocaleString()}`}
        </button>
      ),
  };
}

export interface Col<R> {
  head: string;
  /** A number: right-aligned and never wrapped. */
  num?: boolean;
  /** Text that may run over several lines; every other cell stays on one. */
  wrap?: boolean;
  /** The first column names the row. */
  row?: boolean;
  cell: (row: R) => ReactNode;
  /** What the column says for a row. A column that says the same on every row is left out. */
  same?: (row: R) => string | number | boolean | null | undefined;
}

/**
 * A table of at most ten rows with "Show all N" for the rest. Draws nothing when every column
 * except the first says the same on every row: such a table tells the reader nothing the sentence
 * above it does not.
 */
export function DataTable<R>({
  label,
  rows,
  cols,
  rowKey,
  limit = AT_REST,
}: {
  label: string;
  rows: R[];
  cols: Col<R>[];
  rowKey: (row: R) => string | number;
  limit?: number;
}) {
  const { shown: slice, more } = useAtRest(rows, limit);
  // A column that says "not measured" on every row is kept: that is a fact, not a repeat.
  const repeats = (col: Col<R>): boolean => {
    if (col.same === undefined || rows.length < 2) return false;
    const values = new Set(rows.map(col.same));
    const only = [...values][0];
    return values.size === 1 && only != null;
  };
  const shown = cols.filter((col) => !repeats(col));
  if (rows.length === 0 || shown.every((col) => col.row === true)) return null;
  return (
    <div className="flex flex-col gap-2">
      <div role="region" tabIndex={0} aria-label={label} className="-mx-3 overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">{label}</caption>
          <thead>
            <tr>
              {shown.map((col) => (
                <th
                  key={col.head}
                  scope="col"
                  className={`${THEAD} ${col.num === true ? "text-right whitespace-nowrap" : "text-left"}`}
                >
                  {col.head}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {slice.map((row) => (
              <tr key={rowKey(row)} className="h-10 border-t border-divider">
                {shown.map((col) =>
                  col.row === true ? (
                    <th key={col.head} scope="row" className="px-3 py-1 text-left font-normal whitespace-nowrap text-fg">
                      {col.cell(row)}
                    </th>
                  ) : (
                    <td
                      key={col.head}
                      className={`px-3 py-1 ${col.num === true ? "text-right whitespace-nowrap text-fg-2 tabular-nums" : col.wrap === true ? "min-w-56 text-left text-fg-2" : "text-left whitespace-nowrap text-fg-2"}`}
                    >
                      {col.cell(row)}
                    </td>
                  ),
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {more}
    </div>
  );
}

/** A figure that may never have been measured: never 0. */
export function measured(value: number | null | undefined, show: (n: number) => string): string {
  return value == null ? NOT_MEASURED : show(value);
}

interface TextRow {
  key: string;
  cells: string[];
}

/** A table whose cells are already words. The first cell names the row; `text` columns stand left. */
export function TextTable({
  label,
  columns,
  rows,
}: {
  label: string;
  columns: { label: string; text?: boolean }[];
  rows: TextRow[];
}) {
  return (
    <DataTable<TextRow>
      label={label}
      rows={rows}
      rowKey={(row) => row.key}
      cols={columns.map((column, at) => ({
        head: column.label.charAt(0).toUpperCase() + column.label.slice(1),
        row: at === 0,
        num: at !== 0 && column.text !== true,
        cell: (row) => row.cells[at] ?? "",
        ...(at === 0 ? {} : { same: (row: TextRow) => row.cells[at] }),
      }))}
    />
  );
}

/** A heading over a list of label and count, ten at rest. */
export function CountList({
  heading,
  entries,
}: {
  heading: string;
  entries: readonly { label: string; count: number }[];
}) {
  const { shown, more } = useAtRest(entries);
  if (entries.length === 0) return null;
  return (
    <div className="flex min-w-48 flex-1 flex-col gap-1">
      <h3 className="text-xs text-fg-3">{heading}</h3>
      <ul className="text-sm text-fg-2">
        {shown.map((entry) => (
          <li
            key={entry.label}
            className="flex h-10 items-center justify-between gap-6 border-b border-divider"
          >
            <span>{entry.label}</span>
            <span className="tabular-nums text-fg">{entry.count.toLocaleString()}</span>
          </li>
        ))}
      </ul>
      {more}
    </div>
  );
}
