import { flushSync } from "react-dom";

/*
 * A change of the whole screen, with the browser's own cross-fade where it has one.
 *
 * The browser runs the change a moment after it is asked for, once it has a picture of the old
 * screen. A key or a press that arrives inside that moment would still read the job being left, and
 * decide it. So the change waiting is made first, in `settleFirst`, before any handler reads a thing.
 */

let waiting: (() => void) | null = null;

/** Make the change still waiting for its cross-fade, now. */
function settle(): void {
  const change = waiting;
  waiting = null;
  if (change !== null) flushSync(change);
}

export function step(change: () => void): void {
  settle();
  const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (still || typeof document.startViewTransition !== "function") {
    flushSync(change);
    return;
  }
  waiting = change;
  const fade = document.startViewTransition(() => {
    // Made early, or replaced by a later one, which has a cross-fade of its own.
    if (waiting === change) settle();
  });
  // A cross-fade cut short by the next one says so here. The change itself is made all the same.
  fade.ready.catch(() => undefined);
}

/** Settle before every key and press is read. On the way down, so it comes before all handlers. */
export function settleFirst(): () => void {
  const kinds = ["keydown", "click"] as const;
  for (const kind of kinds) window.addEventListener(kind, settle, true);
  return () => {
    for (const kind of kinds) window.removeEventListener(kind, settle, true);
  };
}
