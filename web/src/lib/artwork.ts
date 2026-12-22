/*
 * Each company's own colour and picture, drawn from its name: the same name is always the same
 * picture, and no picture says anything about the company.
 */

function hash(text: string): number {
  let h = 2166136261;
  for (const c of text) h = Math.imul(h ^ c.charCodeAt(0), 16777619);
  h ^= h >>> 13;
  h = Math.imul(h, 1540483477);
  return (h ^ (h >>> 15)) >>> 0;
}

/** The page's own hue when no job is on screen. */
export const HOME_HUE = 250;
export const hueOf = (company: string): number => hash(company) % 360;

export type Shape =
  | { tag: "circle"; cx: number; cy: number; r: number; fill: string }
  | { tag: "rect"; x: number; y: number; width: number; height: number; fill: string }
  | { tag: "path"; d: string; fill: string };

export interface Artwork {
  ground: string;
  turn: number;
  shapes: Shape[];
}

const at = <T,>(list: readonly T[], i: number): T => list[i % list.length] as T;

export function artworkOf(company: string): Artwork {
  const n = hash(company);
  const h = n % 360;
  const a = `oklch(.60 .15 ${String(h)})`;
  const b = `oklch(.80 .13 ${String((h + 35) % 360)})`;
  const c = `oklch(.34 .09 ${String(h)})`;
  const d = `oklch(.92 .06 ${String((h + 60) % 360)})`;
  const circle = (cx: number, cy: number, r: number, fill: string): Shape => ({ tag: "circle", cx, cy, r, fill });
  const path = (line: string, fill: string): Shape => ({ tag: "path", d: line, fill });
  const kinds: (() => Shape[])[] = [
    () => [circle(100, 100, 78, b), path("M100 22a78 78 0 0 1 0 156z", c), circle(100, 100, 24, d)],
    () => [0, 1, 2, 3].map((i) => circle(0, 200, 190 - i * 46, at([b, c, d, a], i))),
    () =>
      [0, 1, 2, 3, 4].map((i) => ({
        tag: "rect", x: i * 40, y: at([90, 40, 120, 20, 70], i + n), width: 40, height: 200, fill: at([b, c, d], i),
      })),
    () => [
      path("M0 0h100v100a100 100 0 0 1-100-100z", b),
      path("M200 0v100h-100a100 100 0 0 1 100-100z", c),
      path("M0 200v-100h100a100 100 0 0 1-100 100z", d),
      path("M200 200h-100v-100a100 100 0 0 1 100 100z", b),
    ],
    () =>
      [0, 1, 2, 3].flatMap((y) =>
        [0, 1, 2, 3].map((x) => circle(25 + x * 50, 25 + y * 50, 6 + ((n >>> (x + y * 2)) % 4) * 6, at([b, d, c], x + y + n))),
      ),
    () => [path("M0 200L200 0v200z", b), path("M0 200L100 100v100z", c), circle(62, 62, 36, d)],
  ];
  return { ground: a, turn: ((n >>> 13) % 4) * 90, shapes: at(kinds, n >>> 9)() };
}
