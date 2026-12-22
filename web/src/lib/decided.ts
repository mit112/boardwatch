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
export type DecidedKinds = ReadonlyMap<string, DecidedKind>;

export function readDecided(now: number): DecidedKinds {
  const raw = readKept("decided");
  if (typeof raw !== "object" || raw === null) return new Map();
  return new Map(
    Object.entries(raw as Record<string, Partial<DecidedKind> | null>).flatMap(([kind, held]) =>
      typeof held?.id === "number" && typeof held.at === "number" && now - held.at < KEPT_MS
        ? [[kind, { id: held.id, at: held.at }] as const]
        : [],
    ),
  );
}

const store = (kinds: DecidedKinds): DecidedKinds => {
  keep("decided", Object.fromEntries(kinds));
  return kinds;
};

export const withDecided = (kinds: DecidedKinds, jobs: readonly Job[], at: number): DecidedKinds =>
  store(new Map([...kinds, ...jobs.map((job) => [job.kind, { id: job.id, at }] as const)]));

export const withoutDecided = (kinds: DecidedKinds, ids: ReadonlySet<number>): DecidedKinds =>
  store(new Map([...kinds].filter(([, held]) => !ids.has(held.id))));
