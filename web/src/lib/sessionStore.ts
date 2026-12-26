import { useSyncExternalStore } from "react";

import { keep, readKept } from "./kept";
import { EMPTY, GOLD, NO_MOVES, readSession, same, type Moves, type Pool, type Session } from "./session";

/*
 * The session, the saved ones and the reader's own order, kept in this browser. A store and not page
 * state, because the header's More menu opens Senior roles and the rest from any page.
 */

export interface Saved {
  name: string;
  session: Session;
}

export interface SessionState {
  session: Session;
  /** What the reader moved by hand, and the session it was moved in: another one starts unmoved. */
  moved: Moves & { in: Session };
  saved: readonly Saved[];
  /** The session left behind for a list kept apart, to come back to. */
  before: Session | null;
  /** Bumped when a list is opened from the header, so the page shows its first job. Not stored. */
  turn: number;
}

const ids = (raw: unknown): number[] => (Array.isArray(raw) ? raw.filter((id): id is number => typeof id === "number") : []);

function read(): SessionState {
  const moved = readKept("moved") as Record<string, unknown> | null;
  const saved = readKept("sessions");
  const before = readKept("before");
  return {
    session: readSession(readKept("session")),
    moved: { front: ids(moved?.["front"]), later: ids(moved?.["later"]), in: readSession(moved?.["in"]) },
    saved: Array.isArray(saved)
      ? (saved as Partial<Saved>[]).flatMap((entry) =>
          typeof entry?.name === "string" ? [{ name: entry.name, session: readSession(entry.session) }] : [],
        )
      : [],
    before: before === null ? null : readSession(before),
    turn: 0,
  };
}

let current: SessionState | null = null;
const listeners = new Set<() => void>();
const snapshot = (): SessionState => (current ??= read());
function set(patch: Partial<SessionState>): boolean {
  current = { ...snapshot(), ...patch };
  let stored = true;
  if (patch.session !== undefined) stored = keep("session", patch.session) && stored;
  if (patch.moved !== undefined) stored = keep("moved", patch.moved) && stored;
  if (patch.saved !== undefined) stored = keep("sessions", patch.saved) && stored;
  if (patch.before !== undefined) stored = keep("before", patch.before) && stored;
  for (const listener of listeners) listener();
  return stored;
}
function subscribe(listener: () => void): () => void {
  if (listeners.size === 0) current = null; // read again: another tab may have written since
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export const useSessionState = (): SessionState => useSyncExternalStore(subscribe, snapshot);

export const setSession = (session: Session): void => {
  set({ session });
};
/** False when this browser would not store it. */
export const setSaved = (saved: readonly Saved[]): boolean => set({ saved });

export const movesOf = (state: SessionState): Moves => (same(state.moved.in, state.session) ? state.moved : NO_MOVES);
export const setMoves = (moves: Moves): void => {
  set({ moved: { ...moves, in: snapshot().session } });
};

/** The session to come back to: the reader's own, never one of the lists the header opens. */
const own = ({ session, before }: SessionState): Session | null => (session.pool === "jobs" && !same(session, GOLD) ? session : before);

/** Open a list kept apart, whole: what was asked of the jobs to apply to is kept for the way back. */
export function openPool(pool: Pool): void {
  const state = snapshot();
  set({ session: { ...EMPTY, pool }, before: own(state), turn: state.turn + 1 });
}
/** The gold jobs, and the way back to what was asked for before. */
export function openGold(): void {
  const state = snapshot();
  set({ session: GOLD, before: own(state), turn: state.turn + 1 });
}
export function backToJobs(): void {
  set({ session: snapshot().before ?? EMPTY, before: null });
}
