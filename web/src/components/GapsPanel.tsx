import { Fragment, useEffect, useState } from "react";

import { getGaps } from "../api/client";
import type { GapBucket, GapPosting, GapTerm, Gaps } from "../api/types";
import { formatCount, formatFraction, isSafeHttpUrl } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { BUTTON, Explain, Lead, Part, THEAD } from "./PanelParts";

/*
 * T384: what the delivered leads of a window ask for that the master résumé lacks, and what rose
 * since the window before it (`GET /api/gaps`, T383's `boardwatch gaps`). The server does every
 * count and the rising test; this panel decides nothing, it prints. A bucket is a word, never a
 * colour. `problem` is a named state and never an empty, all-gap table. Terms under 10% are
 * hidden until asked, the command's own default, so the two read the same list.
 */

const WINDOWS = [7, 14, 30] as const;
const DEFAULT_DAYS = 30;
const MIN_SHARE = 0.1;

const BUCKET: Record<GapBucket, string> = { gap: "Not on it", mentioned: "On it, not as a skill" };
const RISING_BUCKET: Record<GapBucket, string> = {
  gap: "not on your résumé",
  mentioned: "on your résumé, not as a skill",
};
const PROBLEM: Record<NonNullable<Gaps["problem"]>, string> = {
  no_resume:
    "There is no readable master résumé, so no term can be checked against it. Run `boardwatch tailor init`, then `boardwatch tailor validate`.",
  no_taxonomy:
    "The skills taxonomy could not be loaded, so no requirement term can be recognized. Check your taxonomy override.",
};

type SortKey = "term" | "leads" | "share" | "bucket";
interface Sort {
  key: SortKey;
  direction: "asc" | "desc";
}

function compare(a: GapTerm, b: GapTerm, sort: Sort): number {
  const sign = sort.direction === "asc" ? 1 : -1;
  const primary =
    sort.key === "term"
      ? a.term.localeCompare(b.term)
      : sort.key === "bucket"
        ? BUCKET[a.bucket].localeCompare(BUCKET[b.bucket])
        : a[sort.key] - b[sort.key];
  // Ties keep the server's order: most leads first, then the term.
  return sign * primary || b.leads - a.leads || a.term.localeCompare(b.term);
}

function SortHeader({
  label,
  sortKey,
  sort,
  onSort,
  align,
}: {
  label: string;
  sortKey: SortKey;
  sort: Sort;
  onSort: (key: SortKey) => void;
  align: "left" | "right";
}) {
  const active = sort.key === sortKey;
  return (
    <th
      scope="col"
      aria-sort={active ? (sort.direction === "asc" ? "ascending" : "descending") : "none"}
      className={`${THEAD} ${align === "right" ? "text-right" : "text-left"}`}
    >
      <button
        type="button"
        onClick={() => {
          onSort(sortKey);
        }}
        className={`inline-flex min-h-8 items-center gap-1 rounded-sm text-xs ${active ? "text-fg" : "text-fg-3 hover:text-fg-2"}`}
      >
        {label}
        <span aria-hidden="true" className={active ? "" : "opacity-50"}>
          {active ? (sort.direction === "asc" ? "↑" : "↓") : "↕"}
        </span>
      </button>
    </th>
  );
}

function Example({ posting }: { posting: GapPosting }) {
  const label = `${posting.title} at ${posting.company}`;
  if (!isSafeHttpUrl(posting.url) || posting.url === null) return <span>{label}</span>;
  return (
    <a
      href={posting.url}
      target="_blank"
      rel="noopener noreferrer"
      className="rounded-sm text-fg underline decoration-divider underline-offset-2 hover:decoration-fg-2"
    >
      {label}
      <span className="sr-only"> (opens in a new tab)</span>
    </a>
  );
}

function Rising({ data }: { data: Gaps }) {
  const { comparison: was, window_days: days } = data;
  if (!was.comparable) {
    return (
      <p className="text-sm text-fg-2">
        These {formatCount(days)} days: {formatCount(data.measured)} jobs that named a term; the
        previous {formatCount(days)} days: {formatCount(was.measured)}. Too few jobs to compare:
        each window needs 10.
      </p>
    );
  }
  if (was.rising.length === 0) {
    return (
      <p className="text-sm text-fg-2">
        No term's share rose by 10 points or more since the previous {formatCount(days)} days.
      </p>
    );
  }
  return (
    <ul aria-label="Rising terms" className="text-sm text-fg">
      {was.rising.map((r) => (
        <li key={r.term}>
          {r.term}: {formatFraction(r.previous_share)} → {formatFraction(r.share)} (
          {formatCount(r.previous_leads)} of {formatCount(was.measured)} → {formatCount(r.leads)} of{" "}
          {formatCount(data.measured)} jobs), {RISING_BUCKET[r.bucket]}
        </li>
      ))}
    </ul>
  );
}

function Body({ data }: { data: Gaps }) {
  const [showAll, setShowAll] = useState(false);
  const [more, setMore] = useState(false);
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const [sort, setSort] = useState<Sort>({ key: "leads", direction: "desc" });

  if (data.problem !== null) return <p className="text-sm text-fg">{PROBLEM[data.problem]}</p>;
  if (data.leads === 0) {
    return <Lead>No job was delivered in the last {formatCount(data.window_days)} days.</Lead>;
  }

  const postings = new Map(data.postings.map((p) => [p.posting_id, p]));
  const rows = data.terms
    .filter((t) => showAll || t.share >= MIN_SHARE)
    .sort((a, b) => compare(a, b, sort));
  const shown = more ? rows : rows.slice(0, 10);
  const onSort = (key: SortKey) => {
    setSort((was) =>
      was.key === key
        ? { key, direction: was.direction === "asc" ? "desc" : "asc" }
        : { key, direction: key === "leads" || key === "share" ? "desc" : "asc" },
    );
  };
  // The list column says the same on every row for most stores: then it tells nothing.
  const listVaries = new Set(rows.map((t) => t.lanes.join(", "))).size > 1;
  const columns = 4 + (listVaries ? 1 : 0);

  return (
    <>
      <Part>
        <Lead>
          {formatCount(data.leads)} jobs delivered in the last {formatCount(data.window_days)} days.
          Share is over the {formatCount(data.measured)} whose description named a recognized term.
        </Lead>
        <Explain>
          <p>
            Of the delivered jobs, {formatCount(data.lanes.apply)} are on the apply list,{" "}
            {formatCount(data.lanes.review)} in review and {formatCount(data.lanes.closed)} closed.
            Ineligible jobs are left out.
          </p>
          <p>
            Your bullets and skill groups already claim {formatCount(data.have_terms)} of the terms
            asked for; those are counted, not listed.
          </p>
          <p>
            No recognizable requirements: {formatCount(data.no_requirements)}
            {data.unmeasured > 0 ? ` · Description not readable: ${formatCount(data.unmeasured)}` : ""}
          </p>
        </Explain>
      </Part>
      <Part title={`Rising since the previous ${formatCount(data.window_days)} days`}>
        <Rising data={data} />
      </Part>
      <Part
        title={showAll ? "Every term not claimed by your résumé's skills" : "Terms not claimed by your résumé's skills"}
        end={
          <label className="flex min-h-8 items-center gap-2 text-sm text-fg-2">
            <input
              type="checkbox"
              checked={showAll}
              onChange={(event) => {
                setShowAll(event.target.checked);
              }}
            />
            Also show terms asked for by fewer than 10% of jobs
          </label>
        }
      >
        {rows.length === 0 ? (
          <Lead>
            {data.measured === 0
              ? "No delivered job's description named a recognized term."
              : "No term is asked for by 10% or more of these jobs."}
          </Lead>
        ) : (
          // `relative`: the links' `sr-only` text is absolutely positioned, and without it escapes
          // this clip and widens the page.
          <div className="relative -mx-3 overflow-x-auto">
            <table className="w-full text-sm">
              <caption className="sr-only">Terms asked for and not claimed by your résumé&apos;s skills</caption>
              <thead>
                <tr>
                  <SortHeader label="Term" sortKey="term" sort={sort} onSort={onSort} align="left" />
                  <SortHeader label="Jobs" sortKey="leads" sort={sort} onSort={onSort} align="right" />
                  <SortHeader label="Share" sortKey="share" sort={sort} onSort={onSort} align="right" />
                  {listVaries ? <th scope="col" className={`${THEAD} text-left`}>List</th> : null}
                  <SortHeader label="Your résumé" sortKey="bucket" sort={sort} onSort={onSort} align="left" />
                  <th scope="col" className={`${THEAD} text-right`}>Examples</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((t) => {
                  const examples = t.examples.flatMap((id) => postings.get(id) ?? []);
                  const isOpen = open.has(t.term);
                  return (
                    <Fragment key={t.term}>
                      <tr className="h-10 border-t border-divider">
                        <th scope="row" className="px-3 py-1 text-left font-normal text-fg">{t.term}</th>
                        <td className="px-3 py-1 text-right text-fg-2 tabular-nums">{formatCount(t.leads)}</td>
                        <td className="px-3 py-1 text-right text-fg-2 tabular-nums">{formatFraction(t.share)}</td>
                        {listVaries ? <td className="px-3 py-1 text-left text-fg-2">{t.lanes.join(", ")}</td> : null}
                        <td className="px-3 py-1 text-left whitespace-nowrap text-fg-2">{BUCKET[t.bucket]}</td>
                        <td className="px-3 py-1 text-right">
                          {examples.length === 0 ? (
                            <span className="text-fg-3">None</span>
                          ) : (
                            <button
                              type="button"
                              aria-expanded={isOpen}
                              aria-label={`Examples for ${t.term}`}
                              onClick={() => {
                                setOpen((was) => {
                                  const next = new Set(was);
                                  if (isOpen) next.delete(t.term);
                                  else next.add(t.term);
                                  return next;
                                });
                              }}
                              className="h-8 rounded-sm px-2 text-sm text-fg-2 underline underline-offset-4 hover:text-fg"
                            >
                              {isOpen ? "Hide" : `${examples.length.toLocaleString()} ${examples.length === 1 ? "example" : "examples"}`}
                            </button>
                          )}
                        </td>
                      </tr>
                      {isOpen ? (
                        <tr>
                          <td colSpan={columns + 1} className="px-3 pb-3">
                            <ul className="flex flex-col gap-1 text-sm">
                              {examples.map((p) => (
                                <li key={p.posting_id}>
                                  <Example posting={p} />
                                </li>
                              ))}
                            </ul>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {rows.length <= 10 ? null : (
          <button
            type="button"
            onClick={() => {
              setMore((was) => !was);
            }}
            className={BUTTON}
          >
            {more ? "Show fewer" : `Show all ${rows.length.toLocaleString()}`}
          </button>
        )}
      </Part>
    </>
  );
}

export function GapsPanel() {
  const [days, setDays] = useState<number>(DEFAULT_DAYS);
  const [loaded, setLoaded] = useState<{ days: number; data: Gaps } | null>(null);
  const [failed, setFailed] = useState<number | null>(null);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getGaps(days))
      .then((data) => {
        if (live) setLoaded({ days, data });
      })
      .catch(() => {
        if (live) setFailed(days);
      });
    return () => {
      live = false;
    };
  }, [days]);

  const data = loaded?.days === days ? loaded.data : null;

  return (
    <Panel
      title="Skill gaps"
      end={
        <label className="flex items-center gap-2 text-sm text-fg-2">
          Window
          <select
            value={days}
            onChange={(event) => {
              setFailed(null);
              setDays(Number(event.target.value));
            }}
            className="h-8 rounded-sm border border-control bg-surface px-3 text-sm text-fg hover:border-fg-2"
          >
            {WINDOWS.map((n) => (
              <option key={n} value={n}>
                Last {n} days
              </option>
            ))}
          </select>
        </label>
      }
    >
      {failed === days || data === null ? (
        <p role="status" className="text-sm text-fg-2">
          {failed === days
            ? "Skill gaps could not be loaded."
            : `Loading skill gaps for the last ${String(days)} days. The first load can take a few seconds.`}
        </p>
      ) : (
        <Body key={days} data={data} />
      )}
    </Panel>
  );
}
