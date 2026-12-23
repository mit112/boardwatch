import type { QueueRow } from "../api/types";

/*
 * Where a job is, read from the board's own words. Two different questions, on purpose:
 *
 *   placesOf   which US states (or Remote) a filter may offer. A place it cannot read is
 *              `UNCLEAR`, never a guess, and the screen counts those aloud.
 *   placeKey   whether two postings name the SAME place. It keeps the city, so two offices of one
 *              state stay two jobs.
 */

export const REMOTE = "Remote";
export const UNCLEAR = "Place not clear";

const STATES: Record<string, string> = {
  Alabama: "AL", Alaska: "AK", Arizona: "AZ", Arkansas: "AR", California: "CA", Colorado: "CO", Connecticut: "CT",
  Delaware: "DE", "District of Columbia": "DC", Florida: "FL", Georgia: "GA", Hawaii: "HI", Idaho: "ID", Illinois: "IL",
  Indiana: "IN", Iowa: "IA", Kansas: "KS", Kentucky: "KY", Louisiana: "LA", Maine: "ME", Maryland: "MD",
  Massachusetts: "MA", Michigan: "MI", Minnesota: "MN", Mississippi: "MS", Missouri: "MO", Montana: "MT", Nebraska: "NE",
  Nevada: "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
  "North Dakota": "ND", Ohio: "OH", Oklahoma: "OK", Oregon: "OR", Pennsylvania: "PA", "Puerto Rico": "PR",
  "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", Tennessee: "TN", Texas: "TX", Utah: "UT",
  Vermont: "VT", Virginia: "VA", Washington: "WA", "West Virginia": "WV", Wisconsin: "WI", Wyoming: "WY",
};
const NAME_OF = new Map(Object.entries(STATES).map(([name, code]) => [code, name]));
const BY_LOWER = new Map(Object.keys(STATES).map((name) => [name.toLowerCase(), name]));
/** Cities that boards print alone. Only ones with one obvious reading. */
const CITIES: Record<string, string> = {
  "san francisco": "California", "san jose": "California", "san diego": "California", "los angeles": "California",
  "palo alto": "California", "mountain view": "California", cupertino: "California", seattle: "Washington",
  chicago: "Illinois", austin: "Texas", boston: "Massachusetts", nyc: "New York", "new york city": "New York",
};
/** The parts of a place, each without its ZIP code: "MA 02139" and "Michigan 48226" name their state. */
const partsOf = (text: string): string[] =>
  text.split(/[,;/|·()\-–]/).map((part) => part.trim().replace(/\s+\d{5}$/, ""));
const DC = /washington,?\s*d\.?\s?c\b/i;

type Placed = Pick<QueueRow, "locations" | "location" | "remote_policy">;

/** The place strings the board gave, or none. */
export function placeTexts(row: Placed): string[] {
  const listed = (row.locations ?? []).filter((text) => text.trim() !== "");
  if (listed.length > 0) return listed;
  return row.location == null || row.location.trim() === "" ? [] : [row.location];
}

export function placesOf(row: Placed): string[] {
  const out = new Set<string>();
  if (row.remote_policy === "remote") out.add(REMOTE);
  for (const text of placeTexts(row)) {
    if (/remote/i.test(text)) out.add(REMOTE);
    const isDc = DC.test(text);
    if (isDc) out.add("District of Columbia");
    for (const bit of partsOf(text)) {
      const state = BY_LOWER.get(bit.toLowerCase()) ?? NAME_OF.get(bit) ?? CITIES[bit.toLowerCase()];
      if (state !== undefined && !(isDc && state === "Washington")) out.add(state);
    }
  }
  return out.size === 0 ? [UNCLEAR] : [...out].sort();
}

const COUNTRY = /\b(?:united states of america|united states|u\.?s\.?a?\.?)(?=$|[\s,)])/g;
const STATE_WORDS = Object.entries(STATES)
  // "West Virginia" before "Virginia".
  .sort((a, b) => b[0].length - a[0].length)
  .map(([name, code]) => [new RegExp(`\\b${name.toLowerCase()}\\b`, "g"), code.toLowerCase()] as const);

/** One string for the set of places, the same for "Austin, TX", "Austin, Texas, United States" and "Austin". */
export function placeKey(row: Placed): string {
  const keys = placeTexts(row).map((text) => {
    let plain = text.toLowerCase().replace(COUNTRY, " ");
    for (const [name, code] of STATE_WORDS) plain = plain.replace(name, code);
    // A city that is printed alone gets its state; where the state is there too, this adds nothing.
    for (const bit of partsOf(text)) {
      const state = CITIES[bit.toLowerCase()];
      if (state !== undefined) plain += ` ${(STATES[state] ?? "").toLowerCase()}`;
    }
    return [...new Set(plain.replace(/[^\p{L}]+/gu, " ").trim().split(" "))].sort().join(" ");
  });
  return [...new Set(keys)].sort().join("|");
}
