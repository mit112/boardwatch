import type { QueueDetail, RequirementView } from "../api/types";
import type { JobCheck } from "../components/desk/contracts";
import { classifyRequirements, isEligibilityEntry, requirementState } from "./jobStatus";

/*
 * The checks of one job, as the checks list and the marks in the job text both number them.
 *
 * Built from the contract's requirement entries. An entry with a rule or a disposition is a check.
 * An entry with neither is a skill the posting names that nothing checked: it is never a check, and
 * `uncheckedSkills` counts it apart.
 *
 * Words come from the posting's own requirement wording. Nothing a reader should not see is
 * printed: a rule name, a snake_case field, "rank 3 >= 3", or a value the profile never gave.
 */

/**
 * Where a quoted span sits in the description, as `[start, end)`, or null when it is not there.
 * Exact first — the engine slices its quotes out of this same frozen body — and case-folded as the
 * fallback. Never fuzzier than that: a highlight on text the rule did not read would be a claim
 * about the evidence that is not true.
 */
export function locateQuote(
  body: string,
  quote: string,
  /** Where the server says the quote starts, in characters. Of several exact matches, the nearest. */
  near?: number | null,
): [number, number] | null {
  if (quote === "") return null;
  let start = body.indexOf(quote);
  if (start !== -1 && near != null && body.indexOf(quote, start + 1) !== -1) {
    // The server counts characters and a string index counts UTF-16 units: an emoji is one and two.
    const target = Array.from(body).slice(0, near).join("").length;
    for (let at = start; at !== -1; at = body.indexOf(quote, at + 1)) {
      if (Math.abs(at - target) < Math.abs(start - target)) start = at;
    }
  }
  // Only where lower-casing keeps every length: "İ" lower-cases to two code units, and an offset
  // found in the folded copy would then slice the wrong characters out of the original.
  const folded = body.toLowerCase();
  const foldedQuote = quote.toLowerCase();
  if (start === -1 && folded.length === body.length && foldedQuote.length === quote.length) {
    start = folded.indexOf(foldedQuote);
  }
  return start === -1 ? null : [start, start + quote.length];
}

const MAX_HEADLINE = 90;
const MAX_DETAIL = 120;
/** Marks of machine wording: a snake_case name, a comparison, a rank, a profile path, an abstain. */
const MACHINE = /_|[<>]=?|=|\brank\b|\bprofile\.|\bfacts\b|\bresolved\b|\babstain|\bdisposition\b/i;

function squash(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

function shorten(text: string, max: number): string {
  if (text.length <= max) return text;
  const cut = text.slice(0, max - 1);
  const space = cut.lastIndexOf(" ");
  return `${(space > max / 2 ? cut.slice(0, space) : cut).replace(/[\s,;:.-]+$/, "")}…`;
}

/** Requirement wordings that name a kind of rule. The employer's own words say which one it is. */
const VAGUE = /^(?:Years|Months) of experience scoped to|^An upper bound on/i;
const PLAINER: [RegExp, string][] = [
  [/^The posting requires the applicant to be currently enrolled/i, "Currently enrolled"],
  [/^The posting restricts applicants to a /i, "Only for one "],
  [/^This posting is /i, "This is "],
  [/\bthe posting\b/gi, "the job"],
];

/** Short and plain. The engine's requirement wording when it is plain; else the quoted words. */
function headlineOf(item: RequirementView): string {
  const said = item.quote === null ? "" : squash(item.quote);
  const wording = squash(item.requirement).replace(/\.$/, "");
  if (VAGUE.test(wording) && said !== "" && !MACHINE.test(said)) return shorten(said, MAX_HEADLINE);
  const text = PLAINER.reduce((current, [from, to]) => current.replace(from, to), wording);
  const years = /^At least (\d+) years of total experience$/i.exec(text);
  if (years !== null) return `${years[1] ?? ""}+ years of experience`;
  const months = /^At least (\d+) months of total experience$/i.exec(text);
  if (months !== null) return `${months[1] ?? ""}+ months of experience`;
  if (text !== "" && !MACHINE.test(text)) return shorten(text, MAX_HEADLINE);
  if (said !== "" && !MACHINE.test(said)) return shorten(said, MAX_HEADLINE);
  return "A requirement in the job";
}

function detailOf(item: RequirementView, state: JobCheck["state"]): string | null {
  if (state === "met") return null;
  const said = item.rationale === null ? "" : squash(item.rationale);
  if (said !== "" && said.length <= MAX_DETAIL && !MACHINE.test(said)) return said;
  return state === "unmet" ? "Your profile does not meet this." : "Your profile does not say.";
}

function stateOf(item: RequirementView): JobCheck["state"] {
  const state = requirementState(item);
  if (state === "satisfied") return "met";
  if (state === "unmet") return "unmet";
  return "unknown";
}

/** Checks in the order their marks appear in the text, then the checks with no mark. */
export function checksOf(detail: QueueDetail): JobCheck[] {
  const body = detail.jd_body;
  const found = detail.requirements.filter(isEligibilityEntry).map((item, index) => {
    const quote = item.quote === null || item.quote === "" ? null : item.quote;
    const span = quote === null || body === null ? null : locateQuote(body, quote, item.quote_start);
    return { item, index, quote, span };
  });
  const marked = found
    .filter((entry) => entry.span !== null)
    .sort((a, b) => (a.span as [number, number])[0] - (b.span as [number, number])[0] || a.index - b.index);
  const unmarked = found.filter((entry) => entry.span === null);
  return [...marked, ...unmarked].map(({ item, quote, span }, position) => {
    const state = stateOf(item);
    return {
      number: position + 1,
      state,
      headline: headlineOf(item),
      detail: detailOf(item, state),
      quote,
      span,
      rule: item.rule,
      field: item.profile_field,
    };
  });
}

/** Skills the posting names that nothing checked. Not checks. */
export function uncheckedSkills(detail: QueueDetail): { count: number; names: string[] } {
  const { keywordsPresent, keywordsAbsent } = classifyRequirements(detail.requirements);
  const names = [...keywordsPresent, ...keywordsAbsent]
    .map((item) => squash(item.requirement))
    .filter((name) => name !== "");
  return { count: names.length, names };
}

/** "1 not met, 1 to check, 2 met": only the parts that are not zero. Unmet first, then unknown. */
export function checkCountLine(checks: readonly JobCheck[]): string {
  const n = (state: JobCheck["state"]): number => checks.filter((c) => c.state === state).length;
  const parts = [
    n("unmet") > 0 ? `${String(n("unmet"))} not met` : null,
    n("unknown") > 0 ? `${String(n("unknown"))} to check` : null,
    n("met") > 0 ? `${String(n("met"))} met` : null,
  ].filter((part): part is string => part !== null);
  return parts.length === 0 ? "None found" : parts.join(", ");
}

/** The checks in the order the list shows them: not met, then not known, then met. By number inside each. */
export function checksForList(checks: readonly JobCheck[]): JobCheck[] {
  const rank = { unmet: 0, unknown: 1, met: 2 } as const;
  return [...checks].sort((a, b) => rank[a.state] - rank[b.state] || a.number - b.number);
}
