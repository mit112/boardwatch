import { describe, expect, it } from "vitest";

import { layoutRuns, parseJobText, type JobBlock } from "./jobText";

/** What a block shows, as one string. */
const shownText = (block: JobBlock): string => block.pieces.map((piece) => piece.text).join("");

const kinds = (body: string): string[] => parseJobText(body).map((b) => `${b.kind}:${shownText(b)}`);
const wordsOf = (text: string): string[] => text.split(/\s+/).filter(Boolean);
const shownWords = (blocks: JobBlock[]): string[] => wordsOf(blocks.map(shownText).join(" "));

describe("what becomes a heading", () => {
  it("takes a markdown heading, a bold-only line and a short line ending in a colon", () => {
    expect(kinds("## What you'll do\n\nWrite code.")).toEqual([
      "heading:What you'll do",
      "paragraph:Write code.",
    ]);
    expect(kinds("**About us**\nWe build things.")).toEqual([
      "heading:About us",
      "paragraph:We build things.",
    ]);
    expect(kinds("Requirements:\n- Python\n- SQL")).toEqual([
      "heading:Requirements:",
      "item:Python",
      "item:SQL",
    ]);
  });

  it("takes a short line alone between blank lines with no final full stop", () => {
    expect(kinds("We build things.\n\nAbout the team\n\nWe are small.")).toEqual([
      "paragraph:We build things.",
      "heading:About the team",
      "paragraph:We are small.",
    ]);
  });

  it("keeps a paragraph when the evidence is weak", () => {
    // ends with a full stop; too long; lower-case start; nothing follows; sits inside a paragraph
    expect(kinds("Intro text.\n\nApply today.\n\nMore text.")[1]).toBe("paragraph:Apply today.");
    expect(kinds("Intro.\n\nthis is a lower case line\n\nMore.")[1]).toMatch(/^paragraph/);
    expect(kinds("Intro.\n\nSee the team\n")[1]).toMatch(/^paragraph/);
    expect(kinds("Line one of a wrapped paragraph\nHeading Like Line\nline three")).toHaveLength(1);
    const long = "A".repeat(10) + " " + "word ".repeat(20).trim();
    expect(kinds(`Intro.\n\n${long}\n\nMore.`)[1]).toMatch(/^paragraph/);
  });
});

describe("lists and paragraphs", () => {
  it("reads every bullet and number marker, and hides only the marker", () => {
    const got = kinds("- a\n* b\n• c\n· d\n1. e\n2) f");
    expect(got).toEqual(["a", "b", "c", "d", "e", "f"].map((t) => `item:${t}`));
    expect(parseJobText("1. e\n- g").map((b) => b.ordered)).toEqual([true, false]);
  });

  it("folds single newlines into one paragraph and splits at blank lines", () => {
    const blocks = parseJobText("one\ntwo\r\nthree\n\n\nfour");
    expect(blocks.map((b) => b.kind)).toEqual(["paragraph", "paragraph"]);
    expect(wordsOf(shownText(blocks[0] as JobBlock))).toEqual(["one", "two", "three"]);
  });

  it("continues an item on an indented line", () => {
    expect(kinds("- first part\n  second part\n- next")).toEqual([
      "item:first part\n  second part",
      "item:next",
    ]);
  });

  it("splits a whole body on one line at its bullets", () => {
    expect(kinds("Requirements: • Python • SQL • Go")).toEqual([
      "heading:Requirements:",
      "item:Python",
      "item:SQL",
      "item:Go",
    ]);
  });

  it("keeps a lone star and reads a list that starts on one line", () => {
    expect(kinds("Work on a * b and C**")).toEqual(["paragraph:Work on a * b and C"]);
    expect(kinds("• Python • SQL")).toEqual(["item:Python", "item:SQL"]);
  });

  it("hides the backslash of an escape and nothing else", () => {
    const [block] = parseJobText("Needs 0\\-2 years and a C\\+\\+ habit");
    expect(shownText(block as JobBlock)).toBe("Needs 0-2 years and a C++ habit");
    expect(shownText(parseJobText("keep a \\d here")[0] as JobBlock)).toBe("keep a \\d here");
  });
});

describe("offsets", () => {
  it("points every piece at the same characters in the original body", () => {
    const body = "## Title\r\n\r\n- 0\\-2 years of **Go**\n\nplain tail";
    for (const block of parseJobText(body)) {
      for (const piece of block.pieces) {
        expect(body.slice(piece.start, piece.end)).toBe(piece.text);
        expect(piece.start).toBeGreaterThanOrEqual(block.start);
        expect(piece.end).toBeLessThanOrEqual(block.end);
      }
    }
  });

  it("places a mark by its offset, across a hidden escape, and prints its number once at the end", () => {
    const body = "Intro.\n\n- Needs 0\\-2 years of work\n- Other";
    const span: [number, number] = [body.indexOf("0"), body.indexOf(" of work")];
    const runs = layoutRuns(parseJobText(body), [{ id: 3, span }]);
    const marked = runs.flat().filter((r) => r.ids.includes(3));
    expect(marked.map((r) => r.text).join("")).toBe("0-2 years");
    expect(runs.flat().flatMap((r) => r.ends)).toEqual([3]);
    expect(runs.flat().find((r) => r.ends.length > 0)?.ids).toEqual([3]);
  });

  it("splits overlapping marks into runs that each know their marks", () => {
    const body = "abcdefgh";
    const runs = layoutRuns(parseJobText(body), [
      { id: 1, span: [0, 5] },
      { id: 2, span: [3, 8] },
    ]).flat();
    expect(runs.map((r) => [r.text, r.ids])).toEqual([
      ["abc", [1]],
      ["de", [1, 2]],
      ["fgh", [2]],
    ]);
  });
});

/* ----------------------------------------------------------------------------- the property */

function rng(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const WORDS = ["Go", "C++", "0-2", "full-time", "e.g.", "R&D", "10", "Remote,", "we’re", "résumé", "5+", "(optional)", "a/b", "Python"];
const MARKERS = ["- ", "* ", "• ", "· ", "1. ", "12) "];

describe("the words shown, joined, equal the words of the body", () => {
  it("holds for generated bodies of every shape", () => {
    for (let seed = 1; seed <= 400; seed += 1) {
      const r = rng(seed);
      const pick = <T,>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)] as T;
      const expected: string[] = [];
      let body = "";
      const lines = 1 + Math.floor(r() * 12);
      for (let n = 0; n < lines; n += 1) {
        const ws = Array.from({ length: 1 + Math.floor(r() * 5) }, () => pick(WORDS));
        expected.push(...ws);
        // an escaped hyphen reads the same as a bare one
        const text = ws.map((w) => (w === "0-2" && r() < 0.5 ? "0\\-2" : w)).join(pick([" ", "  ", "\t"]));
        const shape = pick(["plain", "md", "bold", "colon", "bullet", "indented", "oneline"]);
        let line = text;
        if (shape === "md") line = `${pick(["#", "##", "###"])} ${text}`;
        else if (shape === "bold") line = `**${text}**`;
        else if (shape === "bullet") line = pick(MARKERS) + text;
        else if (shape === "indented") line = `   ${text}`;
        else if (shape === "colon") line = `${text}:`;
        if (shape === "colon") expected[expected.length - 1] += ":";
        body += line + pick(["\n", "\n", "\n\n", "\r\n", "\n\n\n"]);
      }
      const blocks = parseJobText(body);
      expect(shownWords(blocks), `seed ${String(seed)}: ${JSON.stringify(body)}`).toEqual(expected);
    }
  });

  it("holds for arbitrary text, where only markup characters may go missing", () => {
    const alphabet = "ab c\n\r\t#*-•·\\_`.:+–";
    const strip = (text: string): string[] =>
      wordsOf(text).map((w) => w.replace(/[#*\-•·\\_`+–]/g, "")).filter(Boolean);
    for (let seed = 1; seed <= 1500; seed += 1) {
      const r = rng(seed * 7919);
      const body = Array.from({ length: Math.floor(r() * 70) }, () => alphabet[Math.floor(r() * alphabet.length)]).join("");
      const blocks = parseJobText(body);
      expect(strip(blocks.map(shownText).join(" ")), JSON.stringify(body)).toEqual(strip(body));
      for (const block of blocks) {
        for (const piece of block.pieces) expect(body.slice(piece.start, piece.end)).toBe(piece.text);
      }
    }
  });
});

describe("a heading whose paragraph starts on the next line", () => {
  const long = "Plan together on Monday, ship small changes during the week, and reflect on Friday.";
  const kinds = (body: string) => parseJobText(body).map((block) => block.kind);
  it("is a heading", () => {
    expect(kinds(`Hello there, we are hiring.\n\nWhat you will do\n${long}`)).toEqual([
      "paragraph",
      "heading",
      "paragraph",
    ]);
  });
  it("is not made of a short line above another short line, or of one mid-paragraph", () => {
    expect(kinds("Acme Inc\n12 Main Street\nBoston")).toEqual(["paragraph"]);
    expect(kinds(`${long}\nWhat you will do\n${long}`)).toEqual(["paragraph"]);
  });
});
