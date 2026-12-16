import { useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";

import type { QueueRow } from "../../api/types";
import { formatAge } from "../../lib/format";
import type { JobAct, JobGroup, JobListProps } from "./contracts";
import { Pager } from "./Pager";

/** The DOM never holds more rows than this, whatever the length of the list. */
export const PAGE_SIZE = 50;

const ACT_KEYS: Record<string, JobAct> = {
  o: "open-form",
  a: "record",
  s: "skip",
  r: "report",
};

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

const sameIds = (a: QueueRow[], b: QueueRow[]): boolean =>
  a.length === b.length && a.every((row, i) => row.posting_id === b[i]?.posting_id);

const isEditable = (el: HTMLElement): boolean =>
  el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);

/*
 * The job list. One tab stop (the selected row, or the first row of the page); arrow keys and
 * `j`/`k` move the SELECTION, so the job beside the list follows. The keys are handled on the list,
 * never on `window`: `a` and `s` write, and a global listener would fire them while the reader
 * typed in the search box. Every guard of `QueueTable.onKeyDown` is kept: only when a row itself
 * has focus, nothing with Cmd, Ctrl or Alt held (Cmd+A must mark nothing), and the acting keys
 * refuse auto-repeat.
 */
export function JobList({
  label,
  rows,
  groups,
  factOf,
  foldedCount,
  selectedId,
  onSelect,
  onEnter,
  onAct,
  toolbar,
  note,
  empty,
}: JobListProps) {
  const [page, setPage] = useState(0);
  const lastPage = Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1);
  const current = Math.min(page, lastPage);
  const start = current * PAGE_SIZE;
  const end = Math.min(rows.length, start + PAGE_SIZE);

  // The selection moved from outside (the page, the URL): show its page.
  const [seenSelected, setSeenSelected] = useState(selectedId);
  if (seenSelected !== selectedId) {
    setSeenSelected(selectedId);
    const at = selectedId === null ? -1 : rows.findIndex((row) => row.posting_id === selectedId);
    if (at !== -1) setPage(Math.floor(at / PAGE_SIZE));
  }

  const panel = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const listbox = useRef<HTMLDivElement>(null);
  /** A row to focus as soon as it is in the DOM (it was on another page). */
  const pending = useRef<number | null>(null);
  /** The row that holds focus, until focus goes somewhere else on purpose. */
  const focused = useRef<number | null>(null);
  const seen = useRef<QueueRow[]>(rows);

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
    if (before === rows || sameIds(before, rows)) {
      seen.current = rows;
      return;
    }
    seen.current = rows;
    const active = document.activeElement;
    const held =
      focused.current !== null &&
      (active === null || active === document.body || listbox.current?.contains(active) === true);
    if (!held) return;
    const index = new Map(rows.map((row, i) => [row.posting_id, i]));
    const anchor =
      selectedId !== null && index.has(selectedId) ? selectedId : (focused.current as number);
    let target = index.has(anchor) ? anchor : null;
    if (target === null) {
      const was = before.findIndex((row) => row.posting_id === anchor);
      const order = [
        ...before.slice(was + 1),
        ...before.slice(0, Math.max(0, was)).reverse(),
      ];
      target = order.find((row) => index.has(row.posting_id))?.posting_id ?? null;
    }
    if (target === null) {
      target = rows[0]?.posting_id ?? null;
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
  }, [rows, selectedId, onSelect]);

  useLayoutEffect(() => {
    if (pending.current !== null && reveal(pending.current)) pending.current = null;
  });

  const slice = rows.slice(start, end);
  const selectedOnPage = slice.some((row) => row.posting_id === selectedId);
  const stopId = selectedOnPage ? selectedId : (slice[0]?.posting_id ?? null);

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
    pending.current = row.posting_id;
    onSelect(row);
    if (reveal(row.posting_id)) pending.current = null;
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement;
    // Only when a row itself has focus, and never while typing in a field.
    if (target.getAttribute("role") !== "option" || isEditable(target)) return;
    // A held modifier means the keystroke belongs to the browser or the OS. Cmd+A must mark
    // nothing. Shift needs no guard: it yields "A"/"S", which match no case below.
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const id = Number(target.dataset["rowId"]);
    const index = rows.findIndex((row) => row.posting_id === id);
    const row = rows[index];
    if (row === undefined) return;
    switch (event.key) {
      case "ArrowDown":
      case "j":
        event.preventDefault();
        return go(index + 1);
      case "ArrowUp":
      case "k":
        event.preventDefault();
        return go(index - 1);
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
      case "o":
      case "a":
      case "s":
      case "r": {
        // The acting keys refuse auto-repeat: a held `a` would walk a write down the list.
        event.preventDefault();
        if (event.repeat) return;
        const act = ACT_KEYS[event.key];
        if (act !== undefined) onAct(act, row);
        return;
      }
      default:
        return;
    }
  };

  const optionOf = (row: QueueRow, at: number, size: number) => {
    const fact = factOf(row);
    const folded = foldedCount(row);
    const place = [
      row.company,
      row.location,
      folded > 0 ? `+${String(folded)} ${folded === 1 ? "place" : "places"}` : null,
    ]
      .filter((part) => part != null && part !== "")
      .join(" · ");
    const key = String(row.posting_id);
    const selected = row.posting_id === selectedId;
    return (
      <div
        key={row.posting_id}
        role="option"
        id={`job-row-${key}`}
        data-row-id={key}
        tabIndex={row.posting_id === stopId ? 0 : -1}
        aria-selected={selected}
        aria-posinset={at + 1}
        aria-setsize={size}
        aria-labelledby={`job-title-${key}`}
        aria-describedby={`job-meta-${key}`}
        onFocus={() => {
          focused.current = row.posting_id;
        }}
        onClick={() => {
          onSelect(row);
        }}
        className={`flex h-16 cursor-pointer flex-col justify-center gap-1 overflow-hidden border-b border-l-4 border-b-divider py-2 pr-6 pl-5 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent ${
          selected ? "border-l-fg bg-surface-3" : "border-l-transparent hover:bg-bg"
        }`}
      >
        {/* Two lines of their own, so a long note below never takes room from the title. */}
        <span className="flex items-center gap-4">
          <span
            id={`job-title-${key}`}
            title={row.title}
            className="min-w-0 flex-1 truncate text-sm font-semibold text-fg"
          >
            {row.title}
          </span>
          <span className="text-xs text-fg-3 tabular-nums">{formatAge(row.posted_days)}</span>
        </span>
        <span className="flex items-center gap-4">
          <span id={`job-meta-${key}`} className="min-w-0 flex-1 truncate text-sm text-fg-3">
            {place}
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
          <Pager
            page={current}
            pageSize={PAGE_SIZE}
            total={rows.length}
            onPage={(next) => {
              turn(next);
              scroller.current?.scrollTo?.({ top: 0 });
            }}
          />
        </>
      )}
    </section>
  );
}
