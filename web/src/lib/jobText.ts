/*
 * A job description as blocks, without changing one word of the employer's text.
 *
 * Real bodies are plain text or light markdown with noise. This file only decides where a heading,
 * a paragraph or a list item starts and ends, and which MARKUP characters (`##`, `**`, a bullet, a
 * list number, the backslash of "0\-2") are left out of the display. Every character that stays is
 * copied from the body, and every block and piece carries its offsets in the ORIGINAL body, so a
 * mark placed by offset (a quoted span) lands on exactly the words the rule read.
 *
 * When unsure, a line is a paragraph. A heading needs strong evidence.
 */

/** A run of the body shown as it is. `text === body.slice(start, end)`, always. */
export interface Piece {
  start: number;
  end: number;
  text: string;
}

export interface JobBlock {
  kind: "heading" | "paragraph" | "item";
  /** Offsets of the whole source of the block, markup included, in the original body. */
  start: number;
  end: number;
  /** What is shown, in order. Hidden markup sits in the gaps between pieces. */
  pieces: Piece[];
  /** Items only: the marker was a number ("1.") rather than a bullet. */
  ordered: boolean;
}

interface Line {
  start: number;
  /** End of the line's text, before its line break. */
  end: number;
  /** Start of the next line, or the body length. */
  next: number;
}

const ESCAPABLE = new Set("\\`*_{}[]()#+-.!|<>~&:;=\"'/,$%^@?".split(""));
const BULLET = /^([ \t]*)([-*•·–+]|\d{1,3}[.)])[ \t]+(?=\S)/;
const MD_HEADING = /^[ \t]{0,3}(#{1,6})[ \t]+/;
const BOLD_ONLY = /^[ \t]*(\*\*|__)(?=\S)(.+?)\1[ \t]*:?[ \t]*$/;
const SHORT_WORDS = 8;
const SHORT_CHARS = 70;

function splitLines(body: string): Line[] {
  const lines: Line[] = [];
  let start = 0;
  while (start <= body.length) {
    let nl = body.indexOf("\n", start);
    if (nl === -1) nl = body.length;
    let end = nl;
    if (end > start && body[end - 1] === "\r") end -= 1;
    lines.push({ start, end, next: Math.min(nl + 1, body.length) });
    if (nl >= body.length) break;
    start = nl + 1;
  }
  return lines;
}

/** A line at least this long is running text, not a label. */
const RUNNING_CHARS = 60;
const LEAD_WORDS = 6;

function isBlank(body: string, line: Line): boolean {
  return body.slice(line.start, line.end).trim() === "";
}

/** The shown runs of `body[start, end)`: trims the edges, hides `**` and the backslash of an escape. */
function piecesOf(body: string, start: number, end: number, hideUnderscorePairs = false): Piece[] {
  let from = start;
  let to = end;
  while (from < to && /\s/.test(body[from] ?? "")) from += 1;
  while (to > from && /\s/.test(body[to - 1] ?? "")) to -= 1;
  const out: Piece[] = [];
  let runStart = from;
  const flush = (upTo: number): void => {
    if (upTo > runStart) out.push({ start: runStart, end: upTo, text: body.slice(runStart, upTo) });
  };
  let i = from;
  while (i < to) {
    const ch = body[i] as string;
    if (ch === "\\" && i + 1 < to && ESCAPABLE.has(body[i + 1] as string)) {
      flush(i);
      // The escaped character is plain text, whatever it would have meant.
      runStart = i + 1;
      i += 2;
    } else if (ch === "*" && body[i + 1] === "*") {
      flush(i);
      i += 2;
      runStart = i;
    } else if (hideUnderscorePairs && ch === "_" && body[i + 1] === "_") {
      flush(i);
      i += 2;
      runStart = i;
    } else {
      i += 1;
    }
  }
  flush(to);
  return out;
}

function hasWords(pieces: Piece[]): boolean {
  return pieces.some((piece) => /\S/.test(piece.text));
}

function make(
  body: string,
  kind: JobBlock["kind"],
  start: number,
  end: number,
  contentStart: number,
  ordered = false,
  contentEnd = end,
  hideUnderscorePairs = false,
): JobBlock | null {
  const pieces = piecesOf(body, contentStart, contentEnd, hideUnderscorePairs);
  if (!hasWords(pieces)) return null;
  return { kind, start, end, pieces, ordered };
}

function wordCount(text: string): number {
  return text.trim().split(/\s+/).filter(Boolean).length;
}

/** A short line that ends in ":" . */
function isColonHeading(text: string): boolean {
  const t = text.trim();
  return t.endsWith(":") && t.length > 1 && t.length <= SHORT_CHARS && wordCount(t) <= SHORT_WORDS;
}

/** A short line that stands alone, starts like a title and does not end like a sentence. */
function isStandaloneHeading(text: string): boolean {
  const t = text.trim();
  if (t === "" || t.length > SHORT_CHARS || wordCount(t) > SHORT_WORDS) return false;
  if (/[.!?,;:]$/.test(t)) return false;
  return /^[\p{Lu}\p{N}]/u.test(t);
}

/** `a • b • c` on one line: the pieces of a bullet list that lost its line breaks. */
function inlineBulletCuts(text: string, offset: number): number[] | null {
  const cuts: number[] = [];
  const re = /(?<=^|\s)[•·](?=\s)/g;
  for (let m = re.exec(text); m !== null; m = re.exec(text)) cuts.push(offset + m.index);
  return cuts.length >= 2 ? cuts : null;
}

export function parseJobText(body: string): JobBlock[] {
  const lines = splitLines(body);
  const blocks: JobBlock[] = [];
  const push = (block: JobBlock | null): void => {
    if (block !== null) blocks.push(block);
  };

  let para: { start: number; end: number } | null = null;
  const closePara = (): void => {
    if (para !== null) push(make(body, "paragraph", para.start, para.end, para.start));
    para = null;
  };
  let item: { start: number; end: number; contentStart: number; ordered: boolean } | null = null;
  const closeItem = (): void => {
    if (item !== null) {
      push(make(body, "item", item.start, item.end, item.contentStart, item.ordered));
    }
    item = null;
  };

  let lastText = lines.length - 1;
  while (lastText > 0 && isBlank(body, lines[lastText] as Line)) lastText -= 1;
  for (let n = 0; n < lines.length; n += 1) {
    const line = lines[n] as Line;
    const text = body.slice(line.start, line.end);
    if (text.trim() === "") {
      closePara();
      closeItem();
      continue;
    }

    const md = MD_HEADING.exec(text);
    if (md !== null) {
      closePara();
      closeItem();
      // "## Title ##": the closing hashes are markup too.
      const closing = /[ \t]+#+[ \t]*$/.exec(text);
      push(
        make(
          body,
          "heading",
          line.start,
          line.end,
          line.start + md[0].length,
          false,
          closing === null ? line.end : line.start + closing.index,
        ),
      );
      continue;
    }

    if (BOLD_ONLY.test(text)) {
      closePara();
      closeItem();
      push(make(body, "heading", line.start, line.end, line.start, false, line.end, true));
      continue;
    }

    const bullet = BULLET.exec(text);
    if (bullet !== null) {
      closePara();
      closeItem();
      const marker = bullet[2] as string;
      if (/[•·]/.test(marker) && inlineBulletCuts(text, line.start) !== null) {
        splitInline(body, line, push);
      } else {
        item = {
          start: line.start,
          end: line.end,
          contentStart: line.start + bullet[0].length,
          ordered: /\d/.test(marker),
        };
      }
      continue;
    }

    const prev = lines[n - 1];
    const next = lines[n + 1];
    const aloneBefore = prev === undefined || isBlank(body, prev);
    const aloneAfter = next !== undefined && isBlank(body, next) && n + 1 < lastText;

    // A line indented under an item continues that item.
    if (item !== null && /^[ \t]{2,}\S/.test(text)) {
      item.end = line.end;
      continue;
    }

    // "What you will do" with its paragraph on the very next line. The next line has to read as
    // running text, so a short line of an address or a hard-wrapped paragraph is not promoted.
    const leadsIn =
      next !== undefined && next.end - next.start >= RUNNING_CHARS && wordCount(text) <= LEAD_WORDS;

    if (
      isColonHeading(text) ||
      (aloneBefore && (aloneAfter || leadsIn) && isStandaloneHeading(text))
    ) {
      closePara();
      closeItem();
      push(make(body, "heading", line.start, line.end, line.start));
      continue;
    }

    closeItem();
    const cuts = inlineBulletCuts(text, line.start);
    if (cuts !== null) {
      closePara();
      splitInline(body, line, push);
      continue;
    }
    if (para === null) para = { start: line.start, end: line.end };
    else para.end = line.end;
  }
  closePara();
  closeItem();
  return blocks;
}

/** One line holding `lead • a • b`: the lead (a heading if it reads like one, else a paragraph) and one item per bullet. */
function splitInline(body: string, line: Line, push: (block: JobBlock | null) => void): void {
  const cuts = inlineBulletCuts(body.slice(line.start, line.end), line.start) ?? [];
  const first = cuts[0] ?? line.end;
  const lead = body.slice(line.start, first);
  if (lead.trim() !== "") {
    push(make(body, isColonHeading(lead) ? "heading" : "paragraph", line.start, first, line.start));
  }
  cuts.forEach((cut, index) => {
    push(make(body, "item", cut, cuts[index + 1] ?? line.end, cut + 1));
  });
}

/* ------------------------------------------------------------------------------------- marks */

/** A span of the body to mark, with the number it carries. */
export interface TextMark {
  id: number;
  span: [number, number];
}

/** A piece of a block cut at mark boundaries. */
export interface Run {
  text: string;
  /** Marks covering this run, by id, ascending. Empty when it is not marked. */
  ids: number[];
  /** Marks whose number is printed right after this run: the last marked run of each. */
  ends: number[];
}

/**
 * The runs of every block with the marks cut in. A mark's number is printed once, after the last
 * run it covers, in the last block it reaches. A mark that covers only hidden markup shows nothing.
 */
export function layoutRuns(blocks: readonly JobBlock[], marks: readonly TextMark[]): Run[][] {
  const out: Run[][] = blocks.map((block) => {
    const runs: (Run & { start: number })[] = [];
    for (const piece of block.pieces) {
      const cuts = new Set<number>([piece.start, piece.end]);
      for (const mark of marks) {
        for (const at of mark.span) if (at > piece.start && at < piece.end) cuts.add(at);
      }
      const sorted = [...cuts].sort((a, b) => a - b);
      for (let i = 0; i + 1 < sorted.length; i += 1) {
        const from = sorted[i] as number;
        const to = sorted[i + 1] as number;
        const ids = marks
          .filter((mark) => mark.span[0] <= from && to <= mark.span[1])
          .map((mark) => mark.id)
          .sort((a, b) => a - b);
        runs.push({
          start: from,
          text: piece.text.slice(from - piece.start, to - piece.start),
          ids,
          ends: [],
        });
      }
    }
    return runs;
  });
  for (const mark of marks) {
    let done = false;
    for (let b = out.length - 1; b >= 0; b -= 1) {
      const runs = out[b] as (Run & { start: number })[];
      for (let r = runs.length - 1; r >= 0; r -= 1) {
        const run = runs[r] as Run;
        if (run.ids.includes(mark.id)) {
          run.ends.push(mark.id);
          done = true;
          break;
        }
      }
      if (done) break;
    }
  }
  return out.map((runs) => runs.map(({ text, ids, ends }) => ({ text, ids, ends })));
}

/** What a block shows, as one string. */
export function shownText(block: JobBlock): string {
  return block.pieces.map((piece) => piece.text).join("");
}
