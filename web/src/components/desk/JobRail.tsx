import { useRef } from "react";
import type { KeyboardEvent } from "react";

import type { JobRailProps, JobViewId } from "./contracts";

/** One list the rail offers. `count` is null for an entry that is not a count of anything. */
export interface RailItem<Id extends string> {
  id: Id;
  label: string;
  /** The heading it stands under; items of one group are drawn together, in order. */
  group: string;
  count: number | null;
  /** Marked current in place of the rule "it is the list on screen". */
  current?: boolean;
  /** Offers a way to delete the item: the Delete key, and a button on hover and focus. */
  removable?: boolean;
}

const SAVED = "view:";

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
  onRemove,
  removeLabel,
}: {
  /** Accessible name of the navigation. */
  label: string;
  items: RailItem<Id>[];
  current: Id;
  onSelect: (id: Id) => void;
  /** Delete an item that is `removable`. Focus moves to a neighbour first, so it never falls to the page. */
  onRemove?: (id: Id) => void;
  /** The name of the delete button of one item. */
  removeLabel?: (item: RailItem<Id>) => string;
}) {
  const groups = [...new Set(views.map((view) => view.group))];
  const nav = useRef<HTMLElement>(null);
  const stop = views.some((view) => view.id === current) ? current : views[0]?.id;

  const remove = (item: RailItem<Id>) => {
    const buttons = [...(nav.current?.querySelectorAll<HTMLButtonElement>("button[data-view]") ?? [])];
    const at = buttons.findIndex((button) => button.dataset["view"] === item.id);
    (buttons[at + 1] ?? buttons[at - 1])?.focus();
    onRemove?.(item.id);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Delete" || event.key === "Backspace") {
      const item = views.find((entry) => entry.id === (event.target as HTMLElement).dataset["view"]);
      if (item?.removable === true && onRemove !== undefined) {
        event.preventDefault();
        if (!event.repeat) remove(item);
      }
      return;
    }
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
                const isCurrent = view.current ?? view.id === current;
                const removable = view.removable === true && onRemove !== undefined;
                return (
                  <li key={view.id} className="group relative">
                    <button
                      type="button"
                      data-view={view.id}
                      tabIndex={view.id === stop ? 0 : -1}
                      aria-current={isCurrent ? "true" : undefined}
                      {...(removable ? { "aria-keyshortcuts": "Delete" } : {})}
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
                    {removable ? (
                      <button
                        type="button"
                        tabIndex={-1}
                        aria-label={removeLabel?.(view) ?? `Delete ${view.label}`}
                        onClick={() => {
                          remove(view);
                        }}
                        className="absolute top-1/2 right-2 flex size-6 -translate-y-1/2 items-center justify-center rounded-sm text-fg-3 opacity-0 group-focus-within:opacity-100 group-hover:opacity-100 hover:bg-bg hover:text-fg focus-visible:opacity-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
                      >
                        <span aria-hidden="true">{"\u00d7"}</span>
                      </button>
                    ) : null}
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

export function JobRail({ views, current, onSelect, saved = [], onSelectSaved, onRemoveSaved }: JobRailProps) {
  const items: RailItem<string>[] = [
    ...views.map(({ id, label, group, rows }) => ({ id, label, group, count: rows.length })),
    ...saved.map(({ name, current: inForce }) => ({
      id: `${SAVED}${name}`,
      label: name,
      group: "Your views",
      count: null,
      current: inForce,
      removable: true,
    })),
  ];
  return (
    <ListRail
      label="Job lists"
      items={items}
      current={current}
      onSelect={(id) => {
        if (id.startsWith(SAVED)) onSelectSaved?.(id.slice(SAVED.length));
        else onSelect(id as JobViewId);
      }}
      onRemove={(id) => {
        onRemoveSaved?.(id.slice(SAVED.length));
      }}
      removeLabel={(item) => `Delete the view ${item.label}`}
    />
  );
}
