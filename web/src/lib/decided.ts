import { keep, readKept } from "./kept";
import type { Job } from "./session";

/*
 * The kinds of job decided on this screen (company, title and place), so that a repost of one stays
 * away after a reload too. Kept a month: after that the same title is more likely a new opening. Only
 * what was decided HERE: a skip from the triage often means "the other copy is the one to keep".
 */

const KEPT_MS = 30 * 86_400_000;

export interface DecidedKind {
  id: number;
  at: number;
}
/** Every copy decided, not the last alone: Undo of one leaves the others decided. */
export type DecidedKinds = ReadonlyMap<string, readonly DecidedKind[]>;

export function readDecided(now: number): DecidedKinds {
  const raw = readKept("decided");
  if (typeof raw !== "object" || raw === null) return new Map();
  return filtered(
    Object.entries(raw).map(([kind, held]) => [kind, Array.isArray(held) ? (held as (Partial<DecidedKind> | null)[]) : []]),
    (held): held is DecidedKind => typeof held?.id === "number" && typeof held.at === "number" && now - held.at < KEPT_MS,
  );
}

function filtered<T>(kinds: Iterable<readonly [string, readonly T[]]>, keeps: (held: T) => held is T & DecidedKind): DecidedKinds {
  return new Map([...kinds].map(([kind, held]) => [kind, held.filter(keeps)] as const).filter(([, held]) => held.length > 0));
}

const store = (kinds: DecidedKinds): DecidedKinds => {
  keep("decided", Object.fromEntries(kinds));
  return kinds;
};

export function withDecided(kinds: DecidedKinds, jobs: readonly Job[], at: number): DecidedKinds {
  const next = new Map(kinds);
  for (const { kind, id } of jobs) next.set(kind, [...(next.get(kind) ?? []).filter((held) => held.id !== id), { id, at }]);
  return store(next);
}

export const withoutDecided = (kinds: DecidedKinds, ids: ReadonlySet<number>): DecidedKinds =>
  store(filtered(kinds, (held): held is DecidedKind => !ids.has(held.id)));
