import { useCallback, useEffect, useState } from "react";

import { getWaiting, markApplied, unapply } from "../api/client";
import type { WaitingResponse, WaitingRow } from "../api/types";
import { Panel } from "../components/desk/DeskFrame";
import { Pager } from "../components/desk/Pager";
import { PAGE_SIZE } from "../components/desk/RecordList";
import { BUTTON } from "../components/PanelParts";
import type { ToastRequest } from "../hooks/useToasts";
import { errorMessage } from "../lib/errorMessage";
import { isSafeHttpUrl } from "../lib/format";

/*
 * OLDER JOBS (T489): good jobs found over 30 days ago that no run has delivered. New jobs come first
 * everywhere else, so these wait here, best match first, and a run delivers them when it has places
 * left. No résumé exists yet for a job on this list.
 */

const days = (n: number): string => (n === 0 ? "today" : n === 1 ? "1 day ago" : `${String(n)} days ago`);

export function WaitingPage({ push }: { push: (request: ToastRequest) => void }) {
  const [data, setData] = useState<WaitingResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [busy, setBusy] = useState<number | null>(null);

  const load = useCallback(
    () =>
      getWaiting()
        .then((response) => {
          setData(response);
          setError(null);
        })
        .catch((caught: unknown) => {
          setError(errorMessage(caught, "The server did not answer."));
        }),
    [],
  );
  useEffect(() => {
    void load();
  }, [load]);

  const applied = (row: WaitingRow): void => {
    const fail = (caught: unknown): void => {
      push({ message: errorMessage(caught, "Could not record that."), tone: "error" });
    };
    setBusy(row.posting_id);
    void markApplied(row.posting_id)
      .then(() => {
        push({
          message: `Application recorded for ${row.company}: ${row.title}.`,
          undo: () => {
            void unapply(row.posting_id).then(load).catch(fail);
          },
        });
        return load();
      })
      .catch(fail)
      .finally(() => {
        setBusy(null);
      });
  };

  if (error !== null) {
    return (
      <div role="alert" className="m-6 flex max-w-xl flex-col items-start gap-3 rounded-md border border-frame bg-surface p-6">
        <h1 className="text-lg text-fg">The older jobs could not be loaded.</h1>
        <p className="text-sm text-fg-2">{error}</p>
        <button type="button" className={BUTTON} onClick={() => void load()}>
          Try again
        </button>
      </div>
    );
  }
  if (data === null) {
    return (
      <p role="status" className="p-6 text-sm text-fg-2">
        Loading the older jobs…
      </p>
    );
  }

  const needle = query.trim().toLowerCase();
  const rows = data.rows.filter((row) =>
    [row.title, row.company, row.location ?? ""].some((text) => text.toLowerCase().includes(needle)),
  );
  const at = Math.min(page, Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1));
  return (
    <div className="mx-auto max-w-[72rem] p-4 min-[2100px]:p-6">
      <h1 className="sr-only">Older jobs</h1>
      <Panel
        title="Older jobs still waiting"
        end={<span className="text-sm text-fg-3 tabular-nums">{rows.length.toLocaleString()}</span>}
      >
        <div className="flex flex-col gap-4">
          <p className="max-w-[68ch] text-sm text-fg-2">
            Good matches found over 30 days ago, best match first. New jobs are delivered before these. A run takes
            from this list when it has places left, and builds the résumé then.
          </p>
          <input
            type="search"
            aria-label="Search title, company or place"
            placeholder="Search older jobs"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setPage(0);
            }}
            className="h-10 w-full max-w-md rounded-sm border border-control bg-surface px-3 text-sm text-fg placeholder:text-fg-3 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
          />
          {rows.length === 0 ? (
            <p className="text-sm text-fg-2">
              {needle !== ""
                ? "No older job matches that search."
                : data.available
                  ? "No older job is waiting."
                  : "This list is written by the nightly run. The first run that writes it has not ended yet."}
            </p>
          ) : (
            <ul aria-label="Older jobs" className="divide-y divide-divider border-t border-divider">
              {rows.slice(at * PAGE_SIZE, (at + 1) * PAGE_SIZE).map((row) => (
                <li key={row.posting_id} className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 py-3">
                  <div className="min-w-0 flex-1 basis-80">
                    <p className="text-sm font-semibold text-fg">{row.title}</p>
                    <p className="text-sm text-fg-2">
                      {row.location === null ? row.company : `${row.company} · ${row.location}`}
                    </p>
                    <p className="text-xs text-fg-3">
                      {`Found ${days(row.found_days)}`}
                      {row.posted_days === null ? "" : `, posted ${days(row.posted_days)}`}
                    </p>
                  </div>
                  <div className="flex gap-2">
                    {row.apply_url !== null && isSafeHttpUrl(row.apply_url) ? (
                      <a
                        className={`${BUTTON} inline-flex items-center`}
                        href={row.apply_url}
                        target="_blank"
                        rel="noreferrer noopener"
                        aria-label={`Open the job page of ${row.title}, ${row.company}`}
                      >
                        Open job page
                      </a>
                    ) : null}
                    <button
                      type="button"
                      className={BUTTON}
                      disabled={busy === row.posting_id}
                      aria-label={`I applied to ${row.title}, ${row.company}`}
                      onClick={() => {
                        applied(row);
                      }}
                    >
                      I applied
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
          {rows.length > PAGE_SIZE ? (
            <div className="-mx-6 -mb-6">
              <Pager page={at} pageSize={PAGE_SIZE} total={rows.length} onPage={setPage} />
            </div>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}
