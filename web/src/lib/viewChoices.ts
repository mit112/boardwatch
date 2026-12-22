import { useSyncExternalStore } from "react";

import { keep, readKept } from "./kept";

/*
 * What is on the Jobs screen, and where Apply opens. One small store, because the View menu in the
 * header changes it and the page under it draws it.
 *
 * The parts are remembered apart for a full and a half window: the reader keeps boardwatch beside
 * the employer's form, and what fits one crowds the other.
 */

export const SCREEN_PARTS = [
  { key: "next", label: "Up next" },
  { key: "art", label: "Company artwork" },
  { key: "skills", label: "Skills" },
  { key: "check", label: "Check first" },
  { key: "work", label: "The work" },
  { key: "kit", label: "Answers to copy, while applying" },
] as const;
export type ScreenPart = (typeof SCREEN_PARTS)[number]["key"];
export type Size = "full" | "half";
export type Parts = Record<ScreenPart, boolean>;

export const APPLY_PLACES = [
  { key: "side", label: "In a window beside this one" },
  { key: "reuse", label: "In one tab, used again for each job" },
  { key: "tab", label: "In a new tab each time" },
] as const;
export type ApplyPlace = (typeof APPLY_PLACES)[number]["key"];

export interface ViewChoices {
  size: Size;
  parts: Record<Size, Parts>;
  applyPlace: ApplyPlace;
}

const ALL: Parts = { next: true, art: true, skills: true, check: true, work: true, kit: true };
const DEFAULTS: Record<Size, Parts> = { full: ALL, half: { ...ALL, next: false } };

/** About half a screen, or too narrow for a second column whatever the screen. */
const sizeNow = (): Size =>
  window.innerWidth < 1500 || window.innerWidth < window.screen.availWidth * 0.72 ? "half" : "full";

function partsFrom(raw: unknown, size: Size): Parts {
  const held = (typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>)[size] : null) as Record<string, unknown> | null;
  const parts = { ...DEFAULTS[size] };
  for (const { key } of SCREEN_PARTS) if (typeof held?.[key] === "boolean") parts[key] = held[key];
  return parts;
}

function read(): ViewChoices {
  const raw = readKept("parts");
  const place = readKept("apply");
  return {
    size: sizeNow(),
    parts: { full: partsFrom(raw, "full"), half: partsFrom(raw, "half") },
    applyPlace: APPLY_PLACES.find((choice) => choice.key === place)?.key ?? "side",
  };
}

let current: ViewChoices | null = null;
const listeners = new Set<() => void>();
const set = (next: ViewChoices): void => {
  current = next;
  for (const listener of listeners) listener();
};
const snapshot = (): ViewChoices => (current ??= read());
const onResize = (): void => {
  const size = sizeNow();
  if (size !== snapshot().size) set({ ...snapshot(), size });
};
function subscribe(listener: () => void): () => void {
  // Read again for the first one: another tab, or a test, may have written since.
  if (listeners.size === 0) {
    current = null;
    window.addEventListener("resize", onResize);
  }
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) window.removeEventListener("resize", onResize);
  };
}

export const useViewChoices = (): ViewChoices => useSyncExternalStore(subscribe, snapshot);

export function togglePart(part: ScreenPart): void {
  const now = snapshot();
  const parts = { ...now.parts, [now.size]: { ...now.parts[now.size], [part]: !now.parts[now.size][part] } };
  keep("parts", parts);
  set({ ...now, parts });
}

export function chooseApplyPlace(applyPlace: ApplyPlace): void {
  keep("apply", applyPlace);
  set({ ...snapshot(), applyPlace });
}
