import { useEffect, useState } from "react";

import { getCompanions, getQueue } from "../api/client";
import type { Companion, QueueResponse } from "../api/types";
import { Panel } from "../components/desk/DeskFrame";
import { Pager } from "../components/desk/Pager";
import { PAGE_SIZE } from "../components/desk/RecordList";
import { FormQuestionBankPanel } from "../components/FormQuestionBank";
import { type NeedsGroup, needsCount, needsYou } from "../lib/needsYou";

/*
 * T300: what only the owner can settle, in one list. Read-only — each group says what to do, and
 * a lead opens in the Jobs view, where it is settled as it is today.
 *
 * The two sources load independently: a companion folder that cannot be read must not hide the
 * held leads, and the other way round.
 */

export function NeedsYouPage() {
  const [queue, setQueue] = useState<QueueResponse | null>(null);
  const [companions, setCompanions] = useState<Companion[]>([]);
  const [failed, setFailed] = useState<string[]>([]);
  const [settled, setSettled] = useState(0);

  useEffect(() => {
    let live = true;
    const done = () => {
      if (live) setSettled((n) => n + 1);
    };
    void Promise.resolve()
      .then(() => getQueue())
      .then((q) => {
        if (live) setQueue(q);
      })
      .catch(() => {
        if (live) setFailed((f) => [...f, "the job list"]);
      })
      .finally(done);
    void Promise.resolve()
      .then(() => getCompanions())
      .then((c) => {
        if (live) setCompanions(c.companions);
      })
      .catch(() => {
        if (live) setFailed((f) => [...f, "companion status"]);
      })
      .finally(done);
    return () => {
      live = false;
    };
  }, []);

  const groups = needsYou(queue, companions);
  const total = needsCount(groups);

  return (
    <div className="flex flex-col gap-4 p-4 min-[2100px]:gap-6 min-[2100px]:p-6">
      <h1 className="sr-only">Needs you</h1>
      {failed.length > 0 ? (
        <p role="alert" className="rounded-md border border-frame bg-surface px-6 py-4 text-sm text-fg">
          Could not load {failed.join(" or ")}, so this list may be incomplete.
        </p>
      ) : null}
      {settled < 2 ? (
        <p role="status" className="text-sm text-fg-2">
          Loading items to review…
        </p>
      ) : (
        <div className="grid grid-cols-[minmax(0,1fr)] items-start gap-4 min-[1100px]:grid-cols-[minmax(0,52rem)_minmax(0,52rem)] min-[2100px]:gap-6">
          <Panel
            title="Waiting on you"
            end={<span className="text-sm text-fg-3 tabular-nums">{total.toLocaleString()}</span>}
          >
            {groups.length === 0 ? (
              <p className="text-sm text-fg-2">Nothing is waiting on you.</p>
            ) : (
              <div className="-mx-6 -my-6 divide-y divide-divider">
                {groups.map((group) => (
                  <Group key={group.key} group={group} />
                ))}
              </div>
            )}
          </Panel>
          <FormQuestionBankPanel />
        </div>
      )}
    </div>
  );
}

/** One reason, closed until it is asked for. Its rows are drawn only while it is open, 50 at a time. */
function Group({ group }: { group: NeedsGroup }) {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState(0);
  const n = group.leads.length + group.items.length;
  const held = group.key.startsWith("held:") && group.key !== "held:other";
  const title = held ? group.todo : group.heading;
  return (
    <details
      aria-label={title}
      onToggle={(event) => {
        setOpen(event.currentTarget.open);
      }}
    >
      <summary className="flex min-h-12 cursor-pointer items-center justify-between gap-4 px-6 py-3 text-sm text-fg hover:bg-surface-2">
        <span aria-hidden="true" className={`text-xs text-fg-3 ${open ? "rotate-90" : ""}`}>
          ▶
        </span>
        <span className="flex-1">{title}</span>
        <span className="text-fg-3 tabular-nums">{n.toLocaleString()}</span>
      </summary>
      {open ? (
        <div className="border-t border-divider bg-bg">
          {title === group.todo ? null : (
            <p className="px-6 pt-4 pb-2 text-sm text-fg-2">{group.todo}</p>
          )}
          <ul className="divide-y divide-divider">
            {group.leads.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map((l) => (
              <li key={l.postingId}>
                <a
                  className="flex min-h-11 flex-wrap items-center justify-between gap-x-4 gap-y-1 px-6 py-2 text-sm text-fg hover:bg-surface-2"
                  href={`#/queue?lead=${String(l.postingId)}`}
                >
                  <span className="font-semibold">{l.title}</span>
                  <span className="text-fg-3">{l.company}</span>
                </a>
              </li>
            ))}
            {group.items.map((i, idx) => (
              <li key={`${i.label}-${String(idx)}`} className="px-6 py-3 text-sm">
                {i.link !== null && /^https?:\/\//.test(i.link) ? (
                  <a
                    className="text-fg underline underline-offset-4"
                    href={i.link}
                    target="_blank"
                    rel="noreferrer noopener"
                  >
                    {i.label}
                  </a>
                ) : (
                  <span className="text-fg">{i.label}</span>
                )}
                {i.reason !== null ? <span className="text-fg-3"> · {i.reason}</span> : null}
              </li>
            ))}
          </ul>
          {group.leads.length > PAGE_SIZE ? (
            <Pager page={page} pageSize={PAGE_SIZE} total={group.leads.length} onPage={setPage} />
          ) : null}
        </div>
      ) : null}
    </details>
  );
}
