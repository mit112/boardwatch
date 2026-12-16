import { useId, useState } from "react";
import type { ReactNode } from "react";

/*
 * A closed panel that answers one question. Its children are not rendered until it is opened, so a
 * page of six of them costs six buttons, not six tables. The title is the question; the button is
 * the heading's only child, which is the pattern a screen reader announces as "heading, button,
 * collapsed".
 *
 * Closing keeps nothing alive: the children unmount, and the next opening starts them fresh.
 */
export function Drilldown({
  title,
  label,
  open: controlled,
  onToggle,
  children,
}: {
  title: string;
  /** The region's accessible name when it should differ from the title. */
  label?: string;
  /** Pass both `open` and `onToggle` when the page must know, or force, the state. */
  open?: boolean;
  onToggle?: (open: boolean) => void;
  children: ReactNode;
}) {
  const [inner, setInner] = useState(false);
  const open = controlled ?? inner;
  const bodyId = useId();
  return (
    <section aria-label={label ?? title} className="rounded-md border border-frame bg-surface">
      <h2 className="text-sm font-semibold text-fg">
        <button
          type="button"
          aria-expanded={open}
          aria-controls={open ? bodyId : undefined}
          onClick={() => {
            if (onToggle === undefined) setInner(!open);
            else onToggle(!open);
          }}
          className="flex min-h-14 w-full items-center justify-between gap-6 rounded-md px-6 py-3 text-left hover:bg-surface-2"
        >
          <span>{title}</span>
          <span aria-hidden="true" className="text-xs font-normal text-fg-3">
            {open ? "Hide" : "Show"}
          </span>
        </button>
      </h2>
      {open ? (
        <div id={bodyId} className="flex flex-col gap-6 border-t border-frame p-6">
          {children}
        </div>
      ) : null}
    </section>
  );
}
