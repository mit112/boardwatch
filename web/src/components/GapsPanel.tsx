import { useEffect, useState } from "react";

import { getGaps } from "../api/client";
import type { GapBucket, GapPosting, GapTerm, Gaps } from "../api/types";
import { EM_DASH, formatCount, formatFraction, isSafeHttpUrl } from "../lib/format";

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
      className={`pr-5 font-normal ${align === "right" ? "text-right" : "text-left"}`}
    >
      <button
        type="button"
        onClick={() => {
          onSort(sortKey);
        }}
        className={`inline-flex min-h-11 items-center gap-1 rounded-sm ${active ? "text-fg" : "text-fg-3 hover:text-fg-2"}`}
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
      <p className="mt-1 text-sm text-fg-2">
        These {formatCount(days)} days: {formatCount(data.measured)} leads that named a term; the
        previous {formatCount(days)} days: {formatCount(was.measured)}. Too few leads to compare:
        each window needs 10.
      </p>
    );
  }
  if (was.rising.length === 0) {
    return (
      <p className="mt-1 text-sm text-fg-2">
        No term's share rose by 10 points or more since the previous {formatCount(days)} days.
      </p>
    );
  }
  return (
    <ul aria-label="Rising terms" className="mt-1 text-sm text-fg">
      {was.rising.map((r) => (
        <li key={r.term}>
          {r.term}: {formatFraction(r.previous_share)} → {formatFraction(r.share)} (
          {formatCount(r.previous_leads)} of {formatCount(was.measured)} → {formatCount(r.leads)} of{" "}
          {formatCount(data.measured)} leads), {RISING_BUCKET[r.bucket]}
        </li>
      ))}
    </ul>
  );
}

function Body({ data }: { data: Gaps }) {
  const [showAll, setShowAll] = useState(false);
  const [sort, setSort] = useState<Sort>({ key: "leads", direction: "desc" });

  if (data.problem !== null) return <p className="mt-2 text-sm text-fg">{PROBLEM[data.problem]}</p>;
  if (data.leads === 0) {
    return (
      <p className="mt-2 text-sm text-fg-2">
        No lead was delivered in the last {formatCount(data.window_days)} days.
      </p>
    );
  }

  const postings = new Map(data.postings.map((p) => [p.posting_id, p]));
  const rows = data.terms
    .filter((t) => showAll || t.share >= MIN_SHARE)
    .sort((a, b) => compare(a, b, sort));
  const onSort = (key: SortKey) => {
    setSort((was) =>
      was.key === key
        ? { key, direction: was.direction === "asc" ? "desc" : "asc" }
        : { key, direction: key === "leads" || key === "share" ? "desc" : "asc" },
    );
  };

  return (
    <>
      <p className="mt-1 text-sm text-fg-2">
        {formatCount(data.leads)} leads delivered in the last {formatCount(data.window_days)} days
        (apply {formatCount(data.lanes.apply)}, review {formatCount(data.lanes.review)}, closed{" "}
        {formatCount(data.lanes.closed)}), ineligible ones left out. Share is over the{" "}
        {formatCount(data.measured)} whose description named a recognized term. Your bullets and skill
        groups already claim {formatCount(data.have_terms)} of the terms asked for; those are counted,
        not listed.
      </p>
      <h4 className="mt-3 text-sm text-fg">Rising since the previous {formatCount(data.window_days)} days</h4>
      <Rising data={data} />
      <label className="mt-2 flex min-h-11 items-center gap-2 text-sm text-fg-2">
        <input
          type="checkbox"
          checked={showAll}
          onChange={(event) => {
            setShowAll(event.target.checked);
          }}
        />
        Also show terms asked for by fewer than 10% of leads
      </label>
      <div className="mt-2 flex flex-wrap items-start gap-x-8 gap-y-2">
        {rows.length === 0 ? (
          <p className="text-sm text-fg-2">
            {data.measured === 0
              ? "No delivered lead's description named a recognized term."
              : "No term is asked for by 10% or more of these leads."}
          </p>
        ) : (
          // `max-w-full`: a flex item is as wide as its table otherwise. `relative`: the links'
          // `sr-only` text is absolutely positioned, and without it escapes this clip and widens the page.
          <div className="relative max-w-full overflow-x-auto">
            <table className="text-sm">
              <caption className="label-micro pb-1 text-left text-fg-3">
                {showAll ? "Every term" : "Terms"} asked for and not claimed by your résumé's skills
              </caption>
              <thead className="text-fg-3">
                <tr>
                  <SortHeader label="Term" sortKey="term" sort={sort} onSort={onSort} align="left" />
                  <SortHeader label="Leads" sortKey="leads" sort={sort} onSort={onSort} align="right" />
                  <SortHeader label="Share" sortKey="share" sort={sort} onSort={onSort} align="right" />
                  <th scope="col" className="pr-5 text-left font-normal">Lanes</th>
                  <SortHeader label="Your résumé" sortKey="bucket" sort={sort} onSort={onSort} align="left" />
                  <th scope="col" className="text-left font-normal">Example postings</th>
                </tr>
              </thead>
              <tbody className="text-fg">
                {rows.map((t) => {
                  const examples = t.examples.flatMap((id) => postings.get(id) ?? []);
                  return (
                    <tr key={t.term} className="align-top">
                      <th scope="row" className="pr-5 text-left font-normal">{t.term}</th>
                      <td className="pr-5 text-right tabular-nums">{formatCount(t.leads)}</td>
                      <td className="pr-5 text-right tabular-nums">{formatFraction(t.share)}</td>
                      <td className="pr-5 text-left">{t.lanes.join(", ")}</td>
                      <td className="whitespace-nowrap pr-5 text-left">{BUCKET[t.bucket]}</td>
                      <td className="min-w-64 text-left">
                        {examples.length === 0 ? (
                          EM_DASH
                        ) : (
                          <ul>
                            {examples.map((p) => (
                              <li key={p.posting_id}>
                                <Example posting={p} />
                              </li>
                            ))}
                          </ul>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        <p className="text-sm text-fg-2">
          No recognizable requirements: {formatCount(data.no_requirements)}
          {data.unmeasured > 0 ? ` · Description not readable: ${formatCount(data.unmeasured)}` : ""}
        </p>
      </div>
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
    <section aria-label="Skill gaps" className="rounded-md bg-surface p-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <h3 className="text-base text-fg">Skill gaps</h3>
        <label className="flex items-center gap-2 text-sm text-fg-2">
          Window
          <select
            value={days}
            onChange={(event) => {
              setFailed(null);
              setDays(Number(event.target.value));
            }}
            className="min-h-11 rounded-sm border border-control bg-surface px-3 text-sm text-fg transition-colors duration-150 ease-in-out hover:border-fg-2"
          >
            {WINDOWS.map((n) => (
              <option key={n} value={n}>
                Last {n} days
              </option>
            ))}
          </select>
        </label>
      </div>
      <p role="status" className="text-sm text-fg-2">
        {failed === days
          ? "Skill gaps could not be loaded."
          : data === null
            ? `Loading skill gaps for the last ${String(days)} days. The first load reads every delivered description and can take a few seconds.`
            : ""}
      </p>
      {data === null || failed === days ? null : <Body key={days} data={data} />}
    </section>
  );
}
