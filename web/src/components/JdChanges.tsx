import { useEffect, useState } from "react";

import { getJdChanges, getVersionDiff } from "../api/client";
import type { JdChangeRow, JdChanges as JdChangesData, VersionDiff } from "../api/types";
import { formatCount, isSafeHttpUrl } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { Explain, Lead, useAtRest } from "./PanelParts";
import { JD_CHANGES_ID } from "./SentRecord";

/*
 * T309: postings whose JD changed after a résumé was built, and after an application was sent. The
 * two lists are never merged: a changed JD after a build means the tailored résumé may be stale;
 * after applying, a requirement may have been added that the application never answered.
 *
 * The title links to the board's own posting; "Compare version A with B" opens the line diff of the
 * two versions under the row (T316). Added and removed lines carry a + or − sign, never colour alone. Imports with no recorded applied date are counted apart and
 * never compared.
 */

function when(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

function Title({ row }: { row: JdChangeRow }) {
  const label = `${row.company} — ${row.title}`;
  if (row.url === null || !isSafeHttpUrl(row.url)) return <span className="text-fg">{label}</span>;
  return (
    <a
      href={row.url}
      target="_blank"
      rel="noopener noreferrer"
      title="Open the board's page for this job in a new tab."
      className="rounded-sm text-fg underline decoration-divider underline-offset-2 hover:decoration-fg-2"
    >
      {label}
    </a>
  );
}

function revisions(row: JdChangeRow): string {
  const n = row.revisions;
  return `${formatCount(n)} ${n === 1 ? "revision" : "revisions"}, latest ${when(row.latest_revised_at)}`;
}

const SIGN = { add: "+", del: "−", same: " ", hunk: "" } as const;
const SIGN_NAME = { add: "added: ", del: "removed: ", same: "", hunk: "" } as const;

function DiffLines({ diff }: { diff: VersionDiff }) {
  if (diff.lines.length === 0) {
    return <p className="mt-1 text-fg-2">No line differs between the two versions.</p>;
  }
  return (
    <ul
      aria-label={`Changes from version ${String(diff.from)} to ${String(diff.to)}`}
      className="mt-1 overflow-x-auto rounded-sm bg-surface-2 p-2 font-mono text-xs"
    >
      {diff.lines.map((l, i) => (
        <li
          key={i}
          className={`whitespace-pre-wrap break-words ${
            l.kind === "add" ? "text-ok" : l.kind === "del" ? "text-bad" : "text-fg-2"
          }`}
        >
          {l.kind === "hunk" ? (
            l.text
          ) : (
            <>
              <span aria-hidden="true">{SIGN[l.kind]} </span>
              <span className="sr-only">{SIGN_NAME[l.kind]}</span>
              {l.text}
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

/** The compare button and, once opened, the diff under the row. Fetched on first open only. */
function Compare({ row, from }: { row: JdChangeRow; from: number }) {
  const [open, setOpen] = useState(false);
  const [diff, setDiff] = useState<VersionDiff | null>(null);
  const [failed, setFailed] = useState(false);
  const to = row.latest_version_id;

  function toggle() {
    const next = !open;
    setOpen(next);
    if (!next || diff !== null) return;
    setFailed(false);
    void Promise.resolve()
      .then(() => getVersionDiff(row.posting_id, from, to))
      .then(setDiff)
      .catch(() => {
        setFailed(true);
      });
  }

  return (
    <>
      <button
        type="button"
        aria-expanded={open}
        onClick={toggle}
        className="rounded-sm text-accent underline underline-offset-2"
      >
        Compare version {from} with {to}
      </button>
      {open ? (
        <div className="mt-1 basis-full text-xs" aria-live="polite">
          {failed ? (
            <p className="text-fg-2">The diff could not be loaded.</p>
          ) : diff === null ? (
            <p className="text-fg-2">Loading the diff…</p>
          ) : (
            <DiffLines diff={diff} />
          )}
        </div>
      ) : null}
    </>
  );
}

const TITLE = "Job text changes";

/** `refresh` changes whenever the applied list reloads, so a status change shows here too. */
export function JdChanges({ refresh }: { refresh?: unknown }) {
  const [data, setData] = useState<JdChangesData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getJdChanges())
      .then((d) => {
        if (!live) return;
        setData(d);
        setFailed(false);
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, [refresh]);

  /* One wrapper that a link can scroll to and focus; the frame itself is the shared Panel. */
  const target = (children: React.ReactNode, busy = false) => (
    <div
      id={JD_CHANGES_ID}
      tabIndex={-1}
      aria-busy={busy}
      className="min-w-0 rounded-md focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg min-[1400px]:col-span-2"
    >
      {children}
    </div>
  );
  if (failed) {
    return target(
      <Panel title={TITLE}>
        <Lead>Job text changes could not be loaded.</Lead>
      </Panel>,
    );
  }
  // The section exists while it loads, so a link to it (SentRecord's) has something to scroll to.
  if (data === null) {
    return target(
      <Panel title={TITLE}>
        <Lead>Loading job text changes…</Lead>
      </Panel>,
      true,
    );
  }
  const { built, applied } = data;

  return target(
    <Panel title={TITLE}>
      <Group
        title="Changed after the résumé was built"
        count={`${formatCount(built.stale)} of ${formatCount(built.checked)}`}
        none="No job text changed after a résumé was built."
        label="Changed after building"
        empty={built.rows.length === 0}
        items={built.rows.map((r) => (
          <li key={r.posting_id} className="flex flex-col gap-1 border-b border-divider py-2">
            <Title row={r} />
            <span className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-fg-3">
              <span>{`Built ${when(r.built_at)} · ${revisions(r)}`}</span>
              <Compare
                key={`${String(r.posting_id)}:${String(r.built_version_id)}:${String(r.latest_version_id)}`}
                row={r}
                from={r.built_version_id}
              />
            </span>
          </li>
        ))}
      />
      <Group
        title="Changed after the application was sent"
        count={`${formatCount(applied.changed)} of ${formatCount(applied.checked)}`}
        none="No job text changed after an application was sent."
        label="Changed after applying"
        empty={applied.rows.length === 0}
        items={applied.rows.map((r) => (
          <li key={r.application_id} className="flex flex-col gap-1 border-b border-divider py-2">
            <Title row={r} />
            <span className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-fg-3">
              <span>
                {`Sent ${when(r.submitted_at)}, now ${r.status} · ${revisions(r)}`}
                {r.sent_version_id === null
                  ? ` · no version was captured when it was sent (latest is version ${String(r.latest_version_id)})`
                  : ""}
              </span>
              {r.sent_version_id === null ? null : (
                <Compare
                  key={`${String(r.posting_id)}:${String(r.sent_version_id)}:${String(r.latest_version_id)}`}
                  row={r}
                  from={r.sent_version_id}
                />
              )}
            </span>
          </li>
        ))}
      />
      <Explain>
        <p>
          {`${formatCount(built.stale)} of ${formatCount(built.checked)} jobs with a tailored résumé were revised after the version it was built from, so that résumé may be stale.`}
          {built.stale > built.rows.length
            ? ` Showing the ${formatCount(built.rows.length)} most recently changed.`
            : ""}
        </p>
        <p>
          {`${formatCount(applied.changed)} of ${formatCount(applied.checked)} dated applications are on a job whose text was revised after they were sent, so a requirement may have been added.`}
          {applied.changed > applied.rows.length
            ? ` Showing the ${formatCount(applied.rows.length)} most recently changed.`
            : ""}{" "}
          {`${formatCount(applied.excluded_imports)} imported with no recorded applied date ${applied.excluded_imports === 1 ? "was" : "were"} not compared`}
          {applied.no_posting_version > 0
            ? `, and ${formatCount(applied.no_posting_version)} name no job text version`
            : ""}
          .
        </p>
        <p>Revisions are counted after the version the résumé was built from, or after the day the application was sent.</p>
      </Explain>
    </Panel>,
  );
}

/** One of the two lists, never merged with the other: a name, how many, and at most ten rows. */
function Group({
  title,
  count,
  none,
  label,
  empty,
  items,
}: {
  title: string;
  count: string;
  none: string;
  label: string;
  empty: boolean;
  items: React.ReactNode[];
}) {
  const { shown, more } = useAtRest(items);
  return (
    <section aria-label={title} className="flex flex-col gap-2">
      <div className="flex items-baseline justify-between gap-4">
        <h3 className="text-sm font-semibold text-fg">{title}</h3>
        <p className="text-sm text-fg-2 tabular-nums">{count}</p>
      </div>
      {empty ? (
        <Lead>{none}</Lead>
      ) : (
        <>
          <ul aria-label={label} className="text-sm">
            {shown}
          </ul>
          {more}
        </>
      )}
    </section>
  );
}
