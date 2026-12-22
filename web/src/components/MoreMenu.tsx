import { useEffect, useRef, useState, type KeyboardEvent } from "react";

export interface MenuItem {
  label: string;
  onSelect: () => void;
}

/** The acts that are used less, behind one button. Arrow keys walk it, Escape gives the focus back. */
export function MoreMenu({
  items,
  label = "More",
  className,
  below = false,
}: {
  items: MenuItem[];
  label?: string;
  className: string;
  /** Opens under its button instead of over it. */
  below?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    menu.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    const away = (event: MouseEvent): void => {
      if (event.target instanceof Node && !menu.current?.contains(event.target) && !trigger.current?.contains(event.target)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", away);
    return () => {
      document.removeEventListener("mousedown", away);
    };
  }, [open]);

  const close = (): void => {
    setOpen(false);
    trigger.current?.focus();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const all = [...(menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])];
    const at = all.indexOf(document.activeElement as HTMLElement);
    const go = (to: number): void => {
      event.preventDefault();
      all[(to + all.length) % all.length]?.focus();
    };
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "ArrowDown") go(at + 1);
    else if (event.key === "ArrowUp") go(at - 1);
    else if (event.key === "Home") go(0);
    else if (event.key === "End") go(all.length - 1);
    else if (event.key === "Tab") setOpen(false);
  };

  return (
    <div className="relative">
      <button
        ref={trigger}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => {
          setOpen((was) => !was);
        }}
        className={className}
      >
        {label}
      </button>
      {open ? (
        <div
          ref={menu}
          role="menu"
          aria-label="More actions"
          onKeyDown={onKeyDown}
          className={`absolute z-10 flex w-72 ${below ? "top-full left-0 mt-2" : "right-0 bottom-full mb-2"} flex-col rounded-md border border-frame bg-surface p-1`}
        >
          {items.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              onClick={() => {
                close();
                item.onSelect();
              }}
              className="min-h-10 rounded-sm px-3 text-left text-sm text-fg hover:bg-surface-3"
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}
