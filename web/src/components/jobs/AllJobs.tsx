import { useRef, useState, type KeyboardEvent, type ReactNode } from "react";

import { ageWords, jobs as countOf, payWords, placeWords } from "../../lib/jobWords";
import type { Job } from "../../lib/session";
import { TIERS } from "../../lib/tiers";
import { Pager } from "../desk/Pager";
import { Sleeve } from "./Sleeve";

const PAGE = 50;

/** The one thing to compare by besides pay: a years bar the profile does not meet, else the skills. */
function standing({ row }: Job): string {
  if (row.years_asked != null && row.years_asked >= 1) return `Asks ${String(row.years_asked)}+ years`;
  return row.coverage == null ? "" : `${String(Math.round(row.coverage * 100))}% of skills`;
}

/*
 * Every job of the session, in the order it comes up, to look over or to decide on several at once.
 * Picks belong to what is on screen: a job that leaves the session is no longer picked.
 */
export function AllJobs({ list, bar, allByHand, onOpen, onSkip, onByHand }: {
  list: readonly Job[];
  bar: ReactNode;
  /** Whether these jobs are all in Apply by hand already, so the move is the other way. */
  allByHand: (jobs: readonly Job[]) => boolean;
  onOpen: (id: number) => void;
  /** Answers false when nothing was started, and the picks stay. */
  onSkip: (jobs: readonly Job[]) => boolean;
  onByHand: (jobs: readonly Job[]) => boolean;
}) {
  const [picks, setPicks] = useState<ReadonlySet<number>>(new Set());
  const [page, setPage] = useState(0);
  const anchor = useRef<number | null>(null);
  const root = useRef<HTMLElement>(null);
  const picked = list.filter((job) => picks.has(job.id));
  const last = Math.max(0, Math.ceil(list.length / PAGE) - 1);
  const at = Math.min(page, last);
  const rows = list.slice(at * PAGE, (at + 1) * PAGE);

  const toggle = (id: number, range: boolean) => {
    const from = list.findIndex((job) => job.id === anchor.current);
    const to = list.findIndex((job) => job.id === id);
    const next = new Set(picks);
    if (range && from !== -1) for (const job of list.slice(Math.min(from, to), Math.max(from, to) + 1)) next.add(job.id);
    else if (!next.delete(id)) next.add(id);
    anchor.current = id;
    setPicks(next);
  };
  const clear = () => {
    setPicks(new Set());
    root.current?.focus();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Escape" && picked.length > 0) {
      event.stopPropagation();
      clear();
      return;
    }
    const step = { j: 1, ArrowDown: 1, k: -1, ArrowUp: -1 }[event.key];
    const all = [...(root.current?.querySelectorAll<HTMLElement>("[data-job]") ?? [])];
    const here = all.findIndex((row) => row.closest("li")?.contains(document.activeElement) === true);
    if (step !== undefined) {
      event.preventDefault();
      event.stopPropagation();
      all[Math.max(0, Math.min(all.length - 1, here + step))]?.focus();
    } else if (event.key === "x" && !event.repeat && here !== -1) {
      event.stopPropagation();
      toggle(Number(all[here]?.dataset["job"]), false);
    }
  };

  const byHand = allByHand(picked);
  return (
    <section ref={root} className="every" aria-label="All jobs of this session" tabIndex={-1} onKeyDown={onKeyDown}>
      <h1 className="sr-only">All jobs of this session</h1>
      {bar}
      <p role="status" className="sr-only">
        {picked.length === 0 ? "" : `${countOf(picked.length)} picked`}
      </p>
      {picked.length === 0 ? null : (
        <div className="picks" role="group" aria-label="Picked jobs">
          <b>{`${countOf(picked.length)} picked`}</b>
          <button type="button" className="alt" onClick={() => { if (onSkip(picked)) clear(); }}>
            {`Skip ${countOf(picked.length)}`}
          </button>
          <button type="button" className="alt" onClick={() => { if (onByHand(picked)) clear(); }}>
            {byHand ? "Move out of Apply by hand" : "Move to Apply by hand"}
          </button>
          <button type="button" className="quiet" onClick={clear}>
            Clear
          </button>
        </div>
      )}
      <ul>
        {rows.map((job) => (
          <li key={job.id} className={picks.has(job.id) ? "picked" : ""}>
            <label className="box">
              <input
                type="checkbox"
                checked={picks.has(job.id)}
                aria-label={`Pick ${job.row.title}, ${job.row.company}`}
                onChange={() => undefined}
                onClick={(event) => {
                  toggle(job.id, event.shiftKey);
                }}
              />
            </label>
            <button
              type="button"
              className="wide-row"
              data-job={job.id}
              onClick={() => {
                onOpen(job.id);
              }}
            >
              <Sleeve company={job.row.company} />
              <span className="who">
                <b>{job.row.title}</b>
                <span>
                  {job.row.job_tier == null ? null : <em data-tier={job.row.job_tier.tier}>{TIERS[job.row.job_tier.tier].label}</em>}
                  {job.row.company}
                </span>
              </span>
              <span className="c-place">{placeWords(job.row)}</span>
              <b className="c-pay">{payWords(job.row.pay) ?? ""}</b>
              <span className="c-skills">{standing(job)}</span>
              <span className="c-age">{job.age === null ? "" : ageWords(job.age)}</span>
            </button>
          </li>
        ))}
      </ul>
      {list.length > PAGE ? <Pager page={at} pageSize={PAGE} total={list.length} onPage={setPage} /> : null}
    </section>
  );
}
