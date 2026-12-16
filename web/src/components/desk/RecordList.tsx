import { useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, ReactNode } from "react";

import type { JobGroup, RowFact } from "./contracts";
import { Pager } from "./Pager";

/** The DOM never holds more rows than this, whatever the length of the list. */
export const PAGE_SIZE = 50;

/** What one row says. `meta` is the second line; `when` is the short text at the end of the first. */
export interface ListItem {
  id: number;
  title: string;
  meta: string;
  when: string;
  fact: RowFact | null;
}

/**
 * Picking several rows, for a screen that acts on them together. Optional: a list without it has no
 * checkboxes, no extra keys and the markup it always had.
 *
 * Which row is picked and which row is the one current job are two facts. Once anything is picked
 * the listbox is `aria-multiselectable` and `aria-selected` means PICKED on every row; the current
 * job is `aria-current` and keeps its bar and ground. Before that, `aria-selected` is the current
 * job, as on every list.
 */
export interface PickProps<T> {
  picked: ReadonlySet<number>;
  /** Cmd or Ctrl click, or `x`: pick the row, or let it go. */
  onToggle: (row: T) => void;
  /** Shift click, or Shift with an arrow: pick every row from where picking began to `row`.
   *  `from` is the row the cursor stood on, which is where picking begins when it has not yet. */
  onRange: (row: T, from: T) => void;
}

export interface RecordListProps<T> {
  /** Accessible name of the list. */
  label: string;
  /** Every row, in order. The list pages it itself, 50 at a time. */
  rows: T[];
  itemOf: (row: T) => ListItem;
  groups?: JobGroup[];
  selectedId: number | null;
  onSelect: (row: T) => void;
  /** Enter on a row: move focus to the record itself. */
  onEnter: (row: T) => void;
  /** Letter keys that act on the focused row. Never fire with a modifier or on auto-repeat. */
  keys?: Record<string, (row: T) => void>;
  pick?: PickProps<T>;
  /** Search, filter and sort controls. */
  toolbar: ReactNode;
  /** One short sentence saying what this list is, when its name is not enough. */
  note?: string;
  /** Shown in place of rows when there are none. */
  empty: ReactNode;
}

interface Segment {
  group: JobGroup | null;
  from: number;
  to: number;
}

/** The runs of one page: each group's part of it, and any rows no group names. */
function segmentsOf(groups: JobGroup[], start: number, end: number): Segment[] {
  const out: Segment[] = [];
  let at = start;
  for (const group of [...groups].sort((a, b) => a.start - b.start)) {
    const from = Math.max(start, group.start, at);
    const to = Math.min(end, group.start + group.count);
    if (from >= to) continue;
    if (from > at) out.push({ group: null, from: at, to: from });
    out.push({ group, from, to });
    at = to;
  }
  if (at < end) out.push({ group: null, from: at, to: end });
  return out;
}

const sameIds = (a: number[], b: number[]): boolean =>
  a.length === b.length && a.every((id, i) => id === b[i]);

const isEditable = (el: HTMLElement): boolean =>
  el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);

/*
 * The list on the left of every screen. One tab stop (the selected row, or the first row of the page); arrow keys and
 * `j`/`k` move the SELECTION, so the record beside the list follows. The keys are handled on the list,
 * never on `window`: `a` and `s` write, and a global listener would fire them while the reader
 * typed in the search box. Every guard of `QueueTable.onKeyDown` is kept: only when a row itself
 * has focus, nothing with Cmd, Ctrl or Alt held (Cmd+A must mark nothing), and the acting keys
 * refuse auto-repeat.
 */
export function RecordList<T>({
  label,
  rows,
  itemOf,
  groups = [],
  selectedId,
  onSelect,
  onEnter,
  keys = {},
  pick,
  toolbar,
  note,
  empty,
}: RecordListProps<T>) {
  const idOf = (row: T): number => itemOf(row).id;
  const [page, setPage] = useState(0);
  const lastPage = Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1);
  const current = Math.min(page, lastPage);
  const start = current * PAGE_SIZE;
  const end = Math.min(rows.length, start + PAGE_SIZE);

  // The selection moved from outside (the page, the URL): show its page.
  const [seenSelected, setSeenSelected] = useState(selectedId);
  if (seenSelected !== selectedId) {
    setSeenSelected(selectedId);
    const at = selectedId === null ? -1 : rows.findIndex((row) => idOf(row) === selectedId);
    if (at !== -1) setPage(Math.floor(at / PAGE_SIZE));
  }

  const panel = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const listbox = useRef<HTMLDivElement>(null);
  /** A row to focus as soon as it is in the DOM (it was on another page). */
  const pending = useRef<number | null>(null);
  /** The row that holds focus, until focus goes somewhere else on purpose. */
  const focused = useRef<number | null>(null);
  const ids = rows.map(idOf);
  const seen = useRef<number[]>(ids);

  const find = (id: number): HTMLElement | null =>
    panel.current?.querySelector<HTMLElement>(`[data-row-id="${String(id)}"]`) ?? null;

  const reveal = (id: number): boolean => {
    const el = find(id);
    if (el === null) return false;
    el.focus();
    el.scrollIntoView?.({ block: "nearest" });
    return true;
  };

  // The list changed. If focus was in it, keep it on the same job; if that job is gone, the next
  // row, then the previous. Focus never falls to <body>.
  useLayoutEffect(() => {
    const before = seen.current;
    if (sameIds(before, ids)) return;
    seen.current = ids;
    const active = document.activeElement;
    const held =
      focused.current !== null &&
      (active === null || active === document.body || listbox.current?.contains(active) === true);
    if (!held) return;
    const index = new Map(ids.map((id, i) => [id, i]));
    const anchor =
      selectedId !== null && index.has(selectedId) ? selectedId : (focused.current as number);
    let target = index.has(anchor) ? anchor : null;
    if (target === null) {
      const was = before.indexOf(anchor);
      const order = [
        ...before.slice(was + 1),
        ...before.slice(0, Math.max(0, was)).reverse(),
      ];
      target = order.find((id) => index.has(id)) ?? null;
    }
    if (target === null) {
      target = ids[0] ?? null;
    }
    if (target === null) {
      panel.current?.focus();
      return;
    }
    const at = index.get(target) ?? 0;
    setPage(Math.floor(at / PAGE_SIZE));
    pending.current = target;
    if (target !== selectedId) {
      const row = rows[at];
      if (row !== undefined) onSelect(row);
    }
    // `ids` is made from `rows` on every draw; `rows` is what changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rows, selectedId, onSelect]);

  useLayoutEffect(() => {
    if (pending.current !== null && reveal(pending.current)) pending.current = null;
  });

  const slice = rows.slice(start, end);
  const selectedOnPage = slice.some((row) => idOf(row) === selectedId);
  const stopId = selectedOnPage ? selectedId : (ids[start] ?? null);

  /** Previous and Next: the selection goes to the new page's first job, or the job beside the list
   *  would be one that is not on screen. */
  const turn = (to: number) => {
    const at = Math.max(0, Math.min(lastPage, to));
    setPage(at);
    const row = rows[at * PAGE_SIZE];
    if (row !== undefined) onSelect(row);
  };

  const go = (to: number) => {
    const row = rows[Math.max(0, Math.min(rows.length - 1, to))];
    if (row === undefined) return;
    const at = rows.indexOf(row);
    setPage(Math.floor(at / PAGE_SIZE));
    pending.current = idOf(row);
    onSelect(row);
    if (reveal(idOf(row))) pending.current = null;
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement;
    // Only when a row itself has focus, and never while typing in a field.
    if (target.getAttribute("role") !== "option" || isEditable(target)) return;
    // A held modifier means the keystroke belongs to the browser or the OS. Cmd+A must mark
    // nothing. Shift needs no guard: it yields "A"/"S", which match no case below.
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const id = Number(target.dataset["rowId"]);
    const index = ids.indexOf(id);
    const row = rows[index];
    if (row === undefined) return;
    switch (event.key) {
      case "ArrowDown":
      case "j": {
        event.preventDefault();
        const below = rows[index + 1];
        if (event.shiftKey && event.key === "ArrowDown" && pick !== undefined && below !== undefined) {
          pick.onRange(below, row);
        }
        return go(index + 1);
      }
      case "ArrowUp":
      case "k": {
        event.preventDefault();
        const above = rows[index - 1];
        if (event.shiftKey && event.key === "ArrowUp" && pick !== undefined && above !== undefined) {
          pick.onRange(above, row);
        }
        return go(index - 1);
      }
      case "x":
        if (pick === undefined) return;
        event.preventDefault();
        if (event.repeat) return;
        return pick.onToggle(row);
      case "Home":
        event.preventDefault();
        return go(0);
      case "End":
        event.preventDefault();
        return go(rows.length - 1);
      case "Enter":
        event.preventDefault();
        if (event.repeat) return;
        return onEnter(row);
      default: {
        const act = Object.hasOwn(keys, event.key) ? keys[event.key] : undefined;
        if (act === undefined) return;
        // The acting keys refuse auto-repeat: a held `a` would walk a write down the list.
        event.preventDefault();
        if (event.repeat) return;
        return act(row);
      }
    }
  };

  const picking = pick !== undefined && pick.picked.size > 0;

  const optionOf = (row: T, at: number, size: number) => {
    const { id, title, meta, when, fact } = itemOf(row);
    const key = String(id);
    const selected = id === selectedId;
    const isPicked = pick?.picked.has(id) === true;
    return (
      <div
        key={id}
        role="option"
        id={`job-row-${key}`}
        data-row-id={key}
        tabIndex={id === stopId ? 0 : -1}
        aria-selected={picking ? isPicked : selected}
        {...(pick !== undefined && selected ? { "aria-current": "true" as const } : {})}
        aria-posinset={at + 1}
        aria-setsize={size}
        aria-labelledby={`job-title-${key}`}
        aria-describedby={`job-meta-${key}`}
        onFocus={() => {
          focused.current = id;
        }}
        onMouseDown={(event) => {
          // Shift selects a run of text, and a click that picks must not.
          if (pick !== undefined && event.shiftKey) event.preventDefault();
        }}
        onClick={(event) => {
          if (pick !== undefined && event.shiftKey) {
            event.currentTarget.focus();
            const from = rows.find((entry) => idOf(entry) === selectedId) ?? row;
            pick.onRange(row, from);
          } else if (pick !== undefined && (event.metaKey || event.ctrlKey)) {
            event.currentTarget.focus();
            pick.onToggle(row);
          } else {
            onSelect(row);
          }
        }}
        className={`relative flex h-16 cursor-pointer flex-col justify-center gap-1 overflow-hidden border-b border-l-4 border-b-divider py-2 pr-6 ${
          picking ? "pl-12" : "pl-5"
        } focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent ${
          selected ? "border-l-fg bg-surface-3" : "border-l-transparent hover:bg-bg"
        }`}
      >
        {picking ? (
          <span
            aria-hidden="true"
            className={`absolute top-1/2 left-4 flex size-4 -translate-y-1/2 items-center justify-center rounded-sm border ${
              isPicked ? "border-fg bg-fg text-bg" : "border-control"
            }`}
          >
            {isPicked ? (
              <svg viewBox="0 0 12 12" className="size-3" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M2.5 6.5l2.5 2.5 4.5-5.5" />
              </svg>
            ) : null}
          </span>
        ) : null}
        {/* Two lines of their own, so a long note below never takes room from the title. */}
        <span className="flex items-center gap-4">
          <span
            id={`job-title-${key}`}
            title={title}
            className="min-w-0 flex-1 truncate text-sm font-semibold text-fg"
          >
            {title}
          </span>
          <span className="text-xs text-fg-3 tabular-nums">{when}</span>
        </span>
        <span className="flex items-center gap-4">
          <span id={`job-meta-${key}`} className="min-w-0 flex-1 truncate text-sm text-fg-3">
            {meta}
          </span>
          <span className={`text-xs ${fact?.tone === "blocker" ? "text-bad" : "text-fg-2"}`}>
            {fact?.text ?? ""}
          </span>
        </span>
      </div>
    );
  };

  const options = (from: number, to: number) =>
    rows.slice(from, to).map((row, i) => optionOf(row, from + i, rows.length));

  return (
    <section
      ref={panel}
      tabIndex={-1}
      aria-label={label}
      className="flex min-h-0 flex-col overflow-hidden rounded-md border border-frame bg-surface focus:outline-none"
    >
      <div className="flex min-h-14 items-center gap-3 border-b border-frame px-6 py-3">{toolbar}</div>
      {note === undefined ? null : (
        <p className="border-b border-divider bg-bg px-6 py-4 text-sm text-fg-2">{note}</p>
      )}
      {rows.length === 0 ? (
        <p className="px-6 py-12 text-center text-sm text-fg-2">{empty}</p>
      ) : (
        <>
          <div ref={scroller} className="min-h-0 flex-1 overflow-auto">
            <div
              ref={listbox}
              role="listbox"
              aria-label={label}
              {...(picking ? { "aria-multiselectable": true } : {})}
              onKeyDown={onKeyDown}
              onBlur={(event) => {
                // Focus went somewhere on purpose. A row that was removed under focus does not
                // blur to anything still in the document, so it keeps the claim.
                const to = event.relatedTarget as Node | null;
                const left = to === null ? event.target.isConnected : !listbox.current?.contains(to);
                if (left) focused.current = null;
              }}
            >
              {segmentsOf(groups, start, end).map((segment) =>
                segment.group === null ? (
                  options(segment.from, segment.to)
                ) : (
                  <div
                    key={segment.group.label}
                    role="group"
                    aria-label={`${segment.group.label}, ${segment.group.count.toLocaleString()}`}
                  >
                    <div
                      aria-hidden="true"
                      className="flex justify-between px-6 pt-4 pb-2 text-xs text-fg-3"
                    >
                      <h3 className="font-semibold text-fg-2">{segment.group.label}</h3>
                      <span className="tabular-nums">{segment.group.count.toLocaleString()}</span>
                    </div>
                    {options(segment.from, segment.to)}
                  </div>
                ),
              )}
            </div>
          </div>
          {rows.length <= PAGE_SIZE ? null : <Pager
            page={current}
            pageSize={PAGE_SIZE}
            total={rows.length}
            onPage={(next) => {
              turn(next);
              scroller.current?.scrollTo?.({ top: 0 });
            }}
          />}
        </>
      )}
    </section>
  );
}
