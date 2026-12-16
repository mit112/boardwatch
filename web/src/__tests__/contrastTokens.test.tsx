import { describe, expect, it } from "vitest";

/*
 * WCAG 2.2 AA, recomputed from the REAL values in `index.css` (light = the `@theme` block, dark =
 * the `data-theme="dark"` block), for every text/surface pair the app paints. The thresholds are
 * the standard's (4.5 for text, 3 for control edges and focus rings); the pinned hexes are the
 * redesign plan's values, written out here rather than read back from the file under test.
 */

function tokens(block: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of block.matchAll(/--color-([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})/g)) out[m[1]!] = m[2]!;
  return out;
}
// The file itself, as text. The web project carries no node typings (and a `?raw` import comes back
// empty under vitest), so the one node module this needs is typed by hand.
// @ts-expect-error -- `node:fs` has no types here
const { readFileSync } = (await import("node:fs")) as {
  readFileSync: (path: string, encoding: "utf8") => string;
};
const css = readFileSync("src/index.css", "utf8") // vitest runs from web/;
const light = tokens(css.slice(css.indexOf("\n@theme {"), css.indexOf("\n@layer base {")));
const darkBlock = css.slice(css.indexOf(':root[data-theme="dark"] {'));
const dark = tokens(darkBlock.slice(0, darkBlock.indexOf("}")));

function luminance(hex: string): number {
  const ch = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * ch[0]! + 0.7152 * ch[1]! + 0.0722 * ch[2]!;
}
function ratio(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi! + 0.05) / (lo! + 0.05);
}

const SURFACES = ["bg", "surface", "surface-2", "surface-3"];
const TEXT = ["fg", "fg-2", "fg-3", "accent", "unknown", "warn", "ok", "bad"];
const NON_TEXT = ["control", "accent"];

describe.each([
  ["light", light],
  ["dark", dark],
])("%s theme contrast", (_name, t) => {
  it.each(TEXT.flatMap((fg) => SURFACES.map((bg) => [fg, bg] as const)))(
    "text %s on %s is at least 4.5",
    (fg, bg) => {
      expect(t[fg], fg).toBeDefined();
      expect(t[bg], bg).toBeDefined();
      expect(ratio(t[fg]!, t[bg]!)).toBeGreaterThanOrEqual(4.5);
    },
  );
  it.each(NON_TEXT.flatMap((fg) => SURFACES.map((bg) => [fg, bg] as const)))(
    "control edge / focus %s on %s is at least 3",
    (fg, bg) => {
      expect(ratio(t[fg]!, t[bg]!)).toBeGreaterThanOrEqual(3);
    },
  );
  it("the frame (a panel's outer border) is visible against the ground and the panel", () => {
    expect(ratio(t["frame"]!, t["bg"]!)).toBeGreaterThanOrEqual(1.4);
    expect(ratio(t["frame"]!, t["surface"]!)).toBeGreaterThanOrEqual(1.4);
  });
  it("the primary button text, and the words inside the highlighter, read", () => {
    expect(ratio(t["on-primary"]!, t["primary"]!)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(t["on-primary"]!, t["primary-strong"]!)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(t["on-mark"]!, t["mark"]!)).toBeGreaterThanOrEqual(4.5);
  });
});

describe("the system-dark block", () => {
  it("carries exactly the explicit dark theme's colours", () => {
    const at = css.indexOf(':root:not([data-theme="light"]) {');
    const block = css.slice(at, css.indexOf("}", at));
    expect(tokens(block)).toEqual(dark);
  });
});

describe("the values the redesign plan fixes", () => {
  it("light grounds and lines", () => {
    expect(light["bg"]).toBe("#f1f1ed");
    expect(light["surface"]).toBe("#ffffff");
    expect(light["surface-3"]).toBe("#e9e9e6");
    expect(light["divider"]).toBe("#d4d4cf");
    expect(light["frame"]).toBe("#bdbdb8");
    expect(light["control"]).toBe("#7c7c78");
  });
  it("dark grounds and lines", () => {
    expect(dark["bg"]).toBe("#0f0f0f");
    expect(dark["surface"]).toBe("#1d1d1d");
    expect(dark["surface-3"]).toBe("#2d2d2d");
    expect(dark["divider"]).toBe("#383838");
    expect(dark["frame"]).toBe("#5a5a5a");
    expect(dark["control"]).toBe("#8a8a8a");
  });
  it("ink is the accent, in both themes", () => {
    expect(light["accent"]).toBe(light["fg"]);
    expect(dark["accent"]).toBe(dark["fg"]);
  });
  it("inks, highlighter, met and block come from the palette", () => {
    expect([light["fg"], light["fg-2"], light["fg-3"]]).toEqual(["#111111", "#3d3d3d", "#595959"]);
    expect([dark["fg"], dark["fg-2"], dark["fg-3"]]).toEqual(["#ececec", "#c6c6c6", "#a6a6a6"]);
    expect([light["mark"], dark["mark"]]).toEqual(["#e9f745", "#ffe27a"]);
    expect([light["ok"], dark["ok"]]).toEqual(["#14532d", "#8fd6a3"]);
    expect([light["bad"], dark["bad"]]).toEqual(["#9b1c1c", "#f2a49c"]);
  });
  it("unknown and the interim warn alias are neutral ink, never a hue", () => {
    for (const t of [light, dark]) {
      for (const k of ["unknown", "warn"]) {
        const h = t[k]!;
        expect(h.slice(1, 3) === h.slice(3, 5) && h.slice(3, 5) === h.slice(5, 7)).toBe(true);
      }
    }
  });
  it("ships four type sizes, two radii and no shadow scale", () => {
    expect(css).toMatch(/--text-\*:\s*initial/);
    expect(css).toMatch(/--shadow-\*:\s*initial/);
    expect(css).toMatch(/--radius-sm:\s*2px/);
    expect(css).toMatch(/--radius-md:\s*4px/);
    expect(css).toMatch(/--text-xs:\s*0\.75rem/);
    expect(css).toMatch(/--text-sm:\s*0\.875rem/);
    expect(css).toMatch(/--text-base:\s*1\.0625rem/);
    expect(css).toMatch(/--text-lg:\s*1\.25rem/);
    expect(css).not.toMatch(/--text-(xl|2xl|4xl):/);
    expect(css).toMatch(/--font-serif:/);
  });
});
