import { useRef } from "react";
import type { KeyboardEvent } from "react";

import type { JobRailProps, JobView } from "./contracts";

const GROUPS: JobView["group"][] = ["To apply", "Kept apart"];

/*
 * The job lists, on the page ground. One tab stop (the current list); the arrow keys, Home and End
 * move focus between the lists, Enter or Space opens the one focused. Moving focus does not switch
 * the list: switching rewrites the whole screen beside it.
 */
export function JobRail({ views, current, onSelect }: JobRailProps) {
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
    <nav ref={nav} aria-label="Job lists" onKeyDown={onKeyDown} className="flex w-52 flex-col gap-8">
      {GROUPS.map((group, g) => {
        const items = views.filter((view) => view.group === group);
        if (items.length === 0) return null;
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
                      <span className="text-xs tabular-nums">{view.rows.length.toLocaleString()}</span>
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
