/*
 * The first screen of a job: what the person would do, in the employer's own words. It starts after
 * the first short line, or label with a colon, that says so and has enough under it; with none it is
 * how the text starts. Markup is dropped, no word is changed, and the whole text is one press away.
 */

const SAYS_THE_WORK =
  /^(?:what you.{0,8}(?:do|work on|be doing|build|own)\b|(?:key |core |your |primary |main |essential |job |principal )*(?:responsibilities|duties|functions)\b|(?:about )?(?:the|this|your) (?:role|job|position|opportunity)\b|(?:job|position|role) (?:description|summary|overview)\b|in this role\b|(?:the |your )?day.to.day\b|a day in the life\b)/i;
/** A heading is short, and says little besides. */
const HEADING_CHARS = 60;
const ENOUGH = 250;
const SHOWN = 1_100;

export interface TheWork {
  /** Whether a heading said where the work is described. */
  found: boolean;
  text: string;
}

const plain = (line: string): string =>
  line
    .replace(/\\(?=[^\w\s])/g, "")
    .replace(/\*\*|__|^\s*#+\s*|^\s*[*•·–-]\s+/g, "")
    .replace(/\s+/g, " ")
    .trim();

export function theWork(body: string): TheWork {
  const lines = body.split("\n").map(plain).filter((line) => line !== "");
  const enoughFrom = (at: number, first: string): boolean =>
    first.length + lines.slice(at + 1).reduce((sum, line) => sum + line.length, 0) > ENOUGH;
  const shown = (first: string, rest: string[]): string => {
    let text = first;
    for (const line of rest) {
      if (text.length > SHOWN) break;
      text += (text === "" ? "" : "\n") + line;
    }
    return text;
  };
  for (const [at, line] of lines.entries()) {
    if (!SAYS_THE_WORK.test(line)) continue;
    // "Responsibilities: design and build" is a heading and its text on one line.
    const colon = line.indexOf(":");
    const label = colon !== -1 && colon <= HEADING_CHARS;
    if (!label && line.length > HEADING_CHARS) continue;
    const first = label ? line.slice(colon + 1).trim() : "";
    if (enoughFrom(at, first)) return { found: true, text: shown(first, lines.slice(at + 1)) };
  }
  return { found: false, text: shown("", lines) };
}
