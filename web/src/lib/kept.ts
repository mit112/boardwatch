/*
 * What this browser remembers for the reader: the session, the saved ones, what is on screen. Every
 * access is wrapped, because storage throws when it is disabled, and a page that cannot remember
 * must still be a page that works.
 */

const PREFIX = "boardwatch.jobs.";

export function readKept(key: string): unknown {
  try {
    return JSON.parse(window.localStorage.getItem(PREFIX + key) ?? "null") as unknown;
  } catch {
    return null;
  }
}

/** False when it could not be stored. */
export function keep(key: string, value: unknown): boolean {
  try {
    window.localStorage.setItem(PREFIX + key, JSON.stringify(value));
    return true;
  } catch {
    return false;
  }
}
