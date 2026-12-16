import { useEffect, useId, useRef, useState } from "react";
import type { ReactNode } from "react";

import { isPlainDesk } from "../../lib/savedViews";
import type { SortState } from "../../lib/sort";
import { FILTER_INPUT_ID } from "../QueueToolbar";

const SORTS: readonly { label: string; sort: SortState }[] = [
  { label: "Best first", sort: { key: "rank", direction: "asc" } },
  { label: "Newest", sort: { key: "age", direction: "asc" } },
  { label: "Company", sort: { key: "company", direction: "asc" } },
  { label: "Follow-up", sort: { key: "follow_up", direction: "asc" } },
];
const encode = (sort: SortState): string => `${sort.key}:${sort.direction}`;

const FIELD =
  "h-8 rounded-sm border border-control bg-surface px-2 text-sm text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";
const BUTTON =
  "inline-flex h-8 items-center rounded-sm border border-control px-3 text-sm text-fg hover:bg-surface-3 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

export interface DeskFilters {
  query: string;
  setQuery: (value: string) => void;
  location: string;
  setLocation: (value: string) => void;
  mode: string;
  setMode: (value: string) => void;
  modeCounts: [string, number][];
  board: string;
  setBoard: (value: string) => void;
  boardCounts: [string, number][];
  hideSimilar: string;
  setHideSimilar: (value: string) => void;
  sort: SortState;
  setSort: (sort: SortState) => void;
}

function Labelled({ label, children }: { label: string; children: (id: string) => ReactNode }) {
  const id = useId();
  return (
    <div>
      <label htmlFor={id} className="mb-1 block text-xs text-fg-3">
        {label}
      </label>
      {children(id)}
    </div>
  );
}

/** Search, filters and order, on one line. Every filter that is on is named on the button. */
export function DeskToolbar({
  filters,
  run,
  onReset,
  onSaveView,
}: {
  filters: DeskFilters;
  /** The run the list is limited to from the address, or null. */
  run: number | null;
  onReset: () => void;
  /** Keeps the search, filters and order under a name; true when it was kept. */
  onSaveView?: (name: string) => boolean;
}) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [hint, setHint] = useState<string | null>(null);
  const nameId = useId();
  const hintId = useId();
  const box = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (event: MouseEvent) => {
      if (box.current?.contains(event.target as Node) !== true) setOpen(false);
    };
    document.addEventListener("mousedown", away);
    return () => {
      document.removeEventListener("mousedown", away);
    };
  }, [open]);

  const on = [
    filters.location.trim() !== "",
    filters.mode !== "",
    filters.board !== "",
    filters.hideSimilar !== "",
    run !== null,
  ].filter(Boolean).length;
  const known = SORTS.some((choice) => encode(choice.sort) === encode(filters.sort));

  return (
    <>
      <input
        id={FILTER_INPUT_ID}
        type="search"
        aria-label="Search jobs"
        placeholder="Search jobs"
        title="Press / to search"
        value={filters.query}
        onChange={(event) => {
          filters.setQuery(event.target.value);
        }}
        className={`${FIELD} min-w-0 flex-1 px-3`}
      />
      <div
        ref={box}
        className="relative"
        onKeyDown={(event) => {
          if (event.key !== "Escape" || !open) return;
          event.stopPropagation();
          setOpen(false);
          button.current?.focus();
        }}
      >
        <button
          ref={button}
          type="button"
          aria-expanded={open}
          onClick={() => {
            setOpen(!open);
          }}
          className={`${BUTTON} ${on > 0 ? "bg-surface-3 font-medium" : ""}`}
        >
          {on === 0 ? "Filter" : `Filter (${String(on)})`}
        </button>
        {open ? (
          <div
            role="group"
            aria-label="Filters"
            className="absolute top-full right-0 z-20 mt-2 flex w-72 flex-col gap-4 rounded-md border border-frame bg-surface p-6"
          >
            <Labelled label="Place">
              {(id) => (
                <input
                  id={id}
                  value={filters.location}
                  onChange={(event) => {
                    filters.setLocation(event.target.value);
                  }}
                  className={`${FIELD} w-full`}
                />
              )}
            </Labelled>
            <Labelled label="Remote or on site">
              {(id) => (
                <select
                  id={id}
                  value={filters.mode}
                  onChange={(event) => {
                    filters.setMode(event.target.value);
                  }}
                  className={`${FIELD} w-full`}
                >
                  <option value="">Any</option>
                  {filters.modeCounts.map(([mode, count]) => (
                    <option key={mode} value={mode}>
                      {`${mode} (${count.toLocaleString()})`}
                    </option>
                  ))}
                </select>
              )}
            </Labelled>
            <Labelled label="Application site">
              {(id) => (
                <select
                  id={id}
                  value={filters.board}
                  onChange={(event) => {
                    filters.setBoard(event.target.value);
                  }}
                  className={`${FIELD} w-full`}
                >
                  <option value="">Any</option>
                  {filters.boardCounts.map(([board, count]) => (
                    <option key={board} value={board}>
                      {`${board} (${count.toLocaleString()})`}
                    </option>
                  ))}
                </select>
              )}
            </Labelled>
            <label className="flex min-h-6 items-center gap-2 text-sm text-fg">
              <input
                type="checkbox"
                checked={filters.hideSimilar !== ""}
                onChange={(event) => {
                  filters.setHideSimilar(event.target.checked ? "1" : "");
                }}
              />
              Show repeats once
            </label>
            {run === null ? null : (
              <p className="text-sm text-fg-2">{`Only jobs from run ${run.toLocaleString()}`}</p>
            )}
            <button type="button" onClick={onReset} className={`${BUTTON} justify-center`}>
              Clear filters
            </button>
            {onSaveView === undefined || isPlainDesk(filters) ? null : (
              <form
                className="flex flex-col gap-2 border-t border-divider pt-4"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (name.trim() === "") {
                    setHint("Name the view first.");
                    return;
                  }
                  if (!onSaveView(name.trim())) return;
                  setName("");
                  setHint(null);
                  setOpen(false);
                  button.current?.focus();
                }}
              >
                <label htmlFor={nameId} className="text-xs text-fg-3">
                  Save this view
                </label>
                <input
                  id={nameId}
                  value={name}
                  maxLength={60}
                  {...(hint === null ? {} : { "aria-describedby": hintId, "aria-invalid": true })}
                  onChange={(event) => {
                    setName(event.target.value);
                    setHint(null);
                  }}
                  className={`${FIELD} w-full`}
                />
                {hint === null ? null : (
                  <p id={hintId} className="text-sm text-fg">
                    {hint}
                  </p>
                )}
                <button type="submit" className={`${BUTTON} justify-center`}>
                  Save
                </button>
              </form>
            )}
          </div>
        ) : null}
      </div>
      <select
        aria-label="Order"
        value={encode(filters.sort)}
        onChange={(event) => {
          const next = SORTS.find((choice) => encode(choice.sort) === event.target.value);
          if (next !== undefined) filters.setSort(next.sort);
        }}
        className={`${FIELD} flex-none`}
      >
        {known ? null : <option value={encode(filters.sort)}>{filters.sort.key}</option>}
        {SORTS.map((choice) => (
          <option key={choice.label} value={encode(choice.sort)}>
            {choice.label}
          </option>
        ))}
      </select>
    </>
  );
}
