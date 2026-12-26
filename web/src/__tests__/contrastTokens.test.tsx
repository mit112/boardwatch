import { describe, expect, it } from "vitest";

/*
 * WCAG 2.2 AA, recomputed from the REAL values in `index.css`: light is the `@theme` block, dark the
 * `data-theme="dark"` block. Every company brings its own hue, so every pair is checked at all 360 of
 * them. The thresholds are the standard's: 4.5 for text, 3 for the edge of a control and a focus ring.
 */

/** Lightness, chroma, and a fixed hue or null for the company's. */
type Token = [number, number, number | null];
function tokens(block: string): Record<string, Token> {
  const out: Record<string, Token> = {};
  for (const m of block.matchAll(/--color-([a-z0-9-]+):\s*oklch\(([\d.]+) ([\d.]+) (var\(--h\)|[\d.]+)\)/g)) {
    out[m[1]!] = [Number(m[2]), Number(m[3]), m[4] === "var(--h)" ? null : Number(m[4])];
  }
  return out;
}
// The file itself, as text. The web project carries no node typings (and a `?raw` import comes back
// empty under vitest), so the one node module this needs is typed by hand.
// @ts-expect-error -- `node:fs` has no types here
const { readFileSync } = (await import("node:fs")) as {
  readFileSync: (path: string, encoding: "utf8") => string;
};
const css = readFileSync("src/index.css", "utf8"); // vitest runs from web/
const light = tokens(css.slice(css.indexOf("\n@theme {"), css.indexOf("\n@layer base {")));
const darkBlock = css.slice(css.indexOf(':root[data-theme="dark"] {'));
const dark = tokens(darkBlock.slice(0, darkBlock.indexOf("}")));

/** Relative luminance of an OKLCH colour on an sRGB screen, which clips what it cannot show. */
function luminance([l, c, own]: Token, hue: number): number {
  const angle = ((own ?? hue) * Math.PI) / 180;
  const [a, b] = [c * Math.cos(angle), c * Math.sin(angle)];
  const L = (l + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const M = (l - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const S = (l - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const clip = (x: number): number => Math.min(1, Math.max(0, x));
  return (
    0.2126 * clip(4.0767416621 * L - 3.3077115913 * M + 0.2309699292 * S) +
    0.7152 * clip(-1.2684380046 * L + 2.6097574011 * M - 0.3413193965 * S) +
    0.0722 * clip(-0.0041960863 * L - 0.7034186147 * M + 1.707614701 * S)
  );
}
const HUES = Array.from({ length: 360 }, (_, i) => i);
/** The worst ratio of two tokens over every company's hue. */
const worst = (one: Token, two: Token): number =>
  Math.min(
    ...HUES.map((hue) => {
      const [hi, lo] = [luminance(one, hue), luminance(two, hue)].sort((x, y) => y - x);
      return (hi! + 0.05) / (lo! + 0.05);
    }),
  );

const SURFACES = ["bg", "surface", "surface-2", "surface-3"];
const TEXT = ["fg", "fg-2", "fg-3", "accent", "unknown", "warn", "ok", "bad"];
const NON_TEXT = ["control", "accent"];

it("the arithmetic is the standard's: white on black is 21 to 1, and a colour on itself 1", () => {
  expect(worst([1, 0, 0], [0, 0, 0])).toBeCloseTo(21, 1);
  expect(worst([0.5, 0.1, null], [0.5, 0.1, null])).toBe(1);
});

describe.each([
  ["light", light],
  ["dark", dark],
])("%s theme contrast, at every hue", (_name, t) => {
  it.each(TEXT.flatMap((fg) => SURFACES.map((bg) => [fg, bg] as const)))("text %s on %s is at least 4.5", (fg, bg) => {
    expect(t[fg], fg).toBeDefined();
    expect(t[bg], bg).toBeDefined();
    expect(worst(t[fg]!, t[bg]!)).toBeGreaterThanOrEqual(4.5);
  });
  it.each(NON_TEXT.flatMap((fg) => SURFACES.map((bg) => [fg, bg] as const)))("control edge or focus %s on %s is at least 3", (fg, bg) => {
    expect(worst(t[fg]!, t[bg]!)).toBeGreaterThanOrEqual(3);
  });
  it("a panel's outer border is visible against the ground and the panel", () => {
    expect(worst(t["frame"]!, t["bg"]!)).toBeGreaterThanOrEqual(1.4);
    expect(worst(t["frame"]!, t["surface"]!)).toBeGreaterThanOrEqual(1.4);
  });
  it("the main button's words, and the words inside the highlighter, read", () => {
    expect(worst(t["on-primary"]!, t["primary"]!)).toBeGreaterThanOrEqual(4.5);
    expect(worst(t["on-primary"]!, t["primary-strong"]!)).toBeGreaterThanOrEqual(4.5);
    expect(worst(t["on-mark"]!, t["mark"]!)).toBeGreaterThanOrEqual(4.5);
    expect(worst(t["on-gold"]!, t["gold"]!)).toBeGreaterThanOrEqual(4.5);
  });
});

describe("the two themes", () => {
  it("the system-dark block carries exactly the explicit dark theme's colours", () => {
    const at = css.indexOf(':root:not([data-theme="light"]) {');
    expect(tokens(css.slice(at, css.indexOf("}", at)))).toEqual(dark);
  });
  it("name the same colours, and every neutral follows the company's hue", () => {
    expect(Object.keys(dark).sort()).toEqual(Object.keys(light).sort());
    const own = ["bad", "gold", "mark", "ok", "on-gold", "on-mark"];
    for (const t of [light, dark]) expect(Object.keys(t).filter((key) => t[key]![2] !== null).sort()).toEqual(own);
  });
});

it("ships four interface sizes, three radii, no shadow scale and one family", () => {
  expect(css).toMatch(/--text-\*:\s*initial/);
  expect(css).toMatch(/--shadow-\*:\s*initial/);
  expect([...css.matchAll(/--text-([a-z]+):/g)].map((m) => m[1])).toEqual(["xs", "sm", "base", "lg"]);
  expect([...css.matchAll(/--radius-([a-z]+):/g)].map((m) => m[1])).toEqual(["sm", "md", "lg", "full"]);
  expect(css).toMatch(/--font-sans: "Schibsted Grotesk"/);
  expect(css).not.toMatch(/--font-serif/);
});
