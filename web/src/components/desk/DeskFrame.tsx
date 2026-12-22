import type { ReactNode } from "react";

import { useMediaQuery } from "../../hooks/useMediaQuery";
import { ListRail, type RailItem } from "./JobRail";

/*
 * The frame of every screen that is not Jobs, on the same grid as Jobs: the lists, the list, the
 * record, and the panels beside it. From 1400 px each column scrolls by itself and the page does
 * not; below 1700 px the lists become a menu above the list; below 1400 px everything stacks and
 * the list keeps a height of its own, so the record under it stays in reach.
 */
export function DeskFrame<Id extends string>({
  title,
  railLabel,
  items,
  current,
  onSelect,
  railFoot,
  list,
  record,
  side,
  whole,
}: {
  /** The page's heading. The navigation already shows it, so it is only there for a screen reader. */
  title: string;
  railLabel: string;
  items: RailItem<Id>[];
  current: Id;
  onSelect: (id: Id) => void;
  /** Quiet lines under the lists. */
  railFoot?: ReactNode;
  list: ReactNode;
  record: ReactNode;
  side: ReactNode;
  /** Set for an entry that is not a list (charts, tables): drawn in place of the other three. */
  whole?: ReactNode;
}) {
  const railWide = useMediaQuery("(min-width: 1700px)");
  return (
    <div className="flex flex-col gap-4 p-4 min-[1400px]:grid min-[1400px]:h-[calc(100dvh-var(--spacing-header))] min-[1400px]:min-h-[36rem] min-[1400px]:grid-cols-[22.5rem_minmax(0,1fr)_23.75rem] min-[1700px]:grid-cols-[13rem_minmax(22.5rem,38.75rem)_minmax(36rem,1fr)_minmax(24rem,35rem)] min-[2100px]:gap-6 min-[2100px]:p-6">
      <h1 className="sr-only">{title}</h1>
      {railWide ? (
        <div className="flex min-h-0 flex-col gap-8 overflow-auto">
          <ListRail label={railLabel} items={items} current={current} onSelect={onSelect} />
          {railFoot}
        </div>
      ) : null}
      <div className={`flex min-h-0 min-w-0 flex-col gap-3 ${whole === undefined ? "" : "col-span-full min-[1700px]:col-span-3 min-[1700px]:col-start-2"}`}>
        {railWide ? null : (
          <div className="flex items-center gap-3">
            <select
              aria-label={railLabel}
              value={current}
              onChange={(event) => {
                onSelect(event.target.value as Id);
              }}
              className="h-9 min-w-0 flex-1 rounded-sm border border-control bg-surface px-3 text-sm font-semibold text-fg"
            >
              {items.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.count === null ? item.label : `${item.label} (${item.count.toLocaleString()})`}
                </option>
              ))}
            </select>
            {railFoot}
          </div>
        )}
        {whole === undefined ? (
          <div className="flex max-h-[60dvh] min-h-0 flex-1 flex-col *:min-h-0 *:flex-1 min-[1400px]:max-h-none">
            {list}
          </div>
        ) : (
          <div className="min-h-0 flex-1 overflow-auto">{whole}</div>
        )}
      </div>
      {whole === undefined ? (
        <>
          <div className="flex min-h-0 min-w-0 flex-col">{record}</div>
          <div className="flex min-h-0 min-w-0 flex-col gap-4 overflow-auto min-[2100px]:gap-6">{side}</div>
        </>
      ) : null}
    </div>
  );
}

/** One framed section with its name in a bar, as on the Jobs screen. */
export function Panel({
  title,
  end,
  children,
  id,
}: {
  title: string;
  /** Quiet text or one control at the end of the bar. */
  end?: ReactNode;
  children: ReactNode;
  id?: string;
}) {
  return (
    <section aria-label={title} {...(id === undefined ? {} : { id })} className="rounded-md border border-frame bg-surface">
      <div className="flex min-h-14 items-center justify-between gap-4 border-b border-frame px-6 py-3">
        <h2 className="text-sm font-semibold text-fg">{title}</h2>
        {end}
      </div>
      <div className="flex flex-col gap-6 p-6">{children}</div>
    </section>
  );
}
