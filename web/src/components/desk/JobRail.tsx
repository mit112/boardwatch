import { useRef } from "react";
import type { KeyboardEvent } from "react";


/** One list the rail offers. `count` is null for an entry that is not a count of anything. */
export interface RailItem<Id extends string> {
  id: Id;
  label: string;
  /** The heading it stands under; items of one group are drawn together, in order. */
  group: string;
  count: number | null;
}

/*
 * The job lists, on the page ground. One tab stop (the current list); the arrow keys, Home and End
 * move focus between the lists, Enter or Space opens the one focused. Moving focus does not switch
 * the list: switching rewrites the whole screen beside it.
 */
export function ListRail<Id extends string>({
  label,
  items: views,
  current,
  onSelect,
}: {
  /** Accessible name of the navigation. */
  label: string;
  items: RailItem<Id>[];
  current: Id;
  onSelect: (id: Id) => void;
}) {
  const groups = [...new Set(views.map((view) => view.group))];
  const nav = useRef<HTMLElement>(null);
  const stop = views.some((view) => view.id === current) ? current : views[0]?.id;

  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
    if (!keys.includes(event.key)) return;
    const buttons = [...(nav.current?.querySelectorAll<HTMLButtonElement>("button[data-view]") ?? [])];
    const at = buttons.findIndex((button) => button === document.activeElement);
    if (at === -1) return;
    event.preventDefault();
    const next =
      event.key === "Home"
        ? 0
        : event.key === "End"
          ? buttons.length - 1
          : Math.max(0, Math.min(buttons.length - 1, at + (event.key === "ArrowDown" ? 1 : -1)));
    buttons[next]?.focus();
  };

  return (
    <nav ref={nav} aria-label={label} onKeyDown={onKeyDown} className="flex w-52 flex-col gap-8">
      {groups.map((group, g) => {
        const items = views.filter((view) => view.group === group);
        const heading = `job-rail-${String(g)}`;
        return (
          <section key={group} aria-labelledby={heading}>
            <h2 id={heading} className="px-3 pb-2 text-xs text-fg-3">
              {group}
            </h2>
            <ul className="flex flex-col">
              {items.map((view) => {
                const isCurrent = view.id === current;
                return (
                  <li key={view.id}>
                    <button
                      type="button"
                      data-view={view.id}
                      tabIndex={view.id === stop ? 0 : -1}
                      aria-current={isCurrent ? "true" : undefined}
                      onClick={() => {
                        onSelect(view.id);
                      }}
                      className={`flex min-h-9 w-full items-center justify-between rounded-md border-l-4 px-3 py-2 text-left text-sm ${
                        isCurrent
                          ? "border-fg bg-surface-3 font-semibold text-fg"
                          : "border-transparent text-fg-2 hover:bg-surface-3"
                      }`}
                    >
                      <span>{view.label}</span>
                      {view.count === null ? null : (
                        <span className="text-xs tabular-nums">{view.count.toLocaleString()}</span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
    </nav>
  );
}
