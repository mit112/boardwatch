import { describe, expect, it } from "vitest";

import type { QueueDetail, RequirementView } from "../api/types";
import { queueRow } from "../test/rows";
import { checkCountLine, checksForList, checksOf, uncheckedSkills } from "./jobChecks";

const BODY =
  "About the team.\n\nRequirements\n- Applicants must be currently enrolled in an accredited degree program\n- Requires 1+ years of professional experience\n- Work in a team.";

function req(over: Partial<RequirementView>): RequirementView {
  return {
    requirement: "Something plain",
    covered: false,
    rule: "some_rule",
    disposition: "met",
    profile_field: null,
    quote: null,
    rationale: null,
    ...over,
  };
}

function detail(requirements: RequirementView[], body: string | null = BODY): QueueDetail {
  return { row: queueRow(), jd_body: body, requirements, board_target: null };
}

describe("checksOf", () => {
  it("numbers by the position of the mark in the text, then the ones with no mark", () => {
    const checks = checksOf(
      detail([
        req({ requirement: "No quote", quote: null, disposition: "unknown" }),
        req({ requirement: "Years", quote: "1+ years of professional experience" }),
        req({ requirement: "Enrolled", quote: "currently enrolled in an accredited degree program", disposition: "unknown" }),
        req({ requirement: "Not in text", quote: "words that are not in the body" }),
      ]),
    );
    expect(checks.map((c) => [c.number, c.headline])).toEqual([
      [1, "Enrolled"],
      [2, "Years"],
      [3, "No quote"],
      [4, "Not in text"],
    ]);
    const enrolled = checks[0];
    const start = BODY.indexOf("currently enrolled");
    expect(enrolled?.span).toEqual([start, start + "currently enrolled in an accredited degree program".length]);
    expect(checks[2]?.span).toBeNull();
    expect(checks[3]?.span).toBeNull();
  });

  it("marks the phrase the rule read when the same words stand in the text twice", () => {
    // The emoji is one character to the server and two units to a string index.
    const body = "\u{1F44B} Nice to have: 5+ years. Required: 5+ years.";
    const second = body.lastIndexOf("5+ years");
    const asked = (quote_start?: number | null) =>
      checksOf(detail([req({ quote: "5+ years", ...(quote_start === undefined ? {} : { quote_start }) })], body))[0]?.span;
    expect(asked(second - 1)).toEqual([second, second + 8]);
    expect(asked(body.indexOf("5+ years") - 1)).toEqual([body.indexOf("5+ years"), body.indexOf("5+ years") + 8]);
    // An older server does not say: the first one, as before.
    expect(asked()).toEqual([body.indexOf("5+ years"), body.indexOf("5+ years") + 8]);
  });

  it("reads state from the disposition, never from covered", () => {
    const states = checksOf(
      detail([
        req({ disposition: "met", covered: false }),
        req({ disposition: "unmet", covered: true }),
        req({ disposition: "unknown" }),
        req({ disposition: null, rule: "r" }),
      ]),
    ).map((c) => c.state);
    expect(states).toEqual(["met", "unmet", "unknown", "unknown"]);
  });

  it("keeps skills out of the checks and counts them apart", () => {
    const d = detail([
      req({}),
      req({ rule: null, disposition: null, requirement: "kubernetes", covered: false }),
      req({ rule: null, disposition: null, requirement: "python", covered: true }),
    ]);
    expect(checksOf(d)).toHaveLength(1);
    expect(uncheckedSkills(d)).toEqual({ count: 2, names: ["python", "kubernetes"] });
  });

  it("never prints a rule name, snake_case, a rank comparison or an invented profile value", () => {
    const checks = checksOf(
      detail([
        req({
          requirement: "degree_level",
          rule: "degree_level",
          disposition: "unmet",
          quote: "1+ years of professional experience",
          rationale: "rank 3 >= 3",
        }),
        req({
          requirement: "Must be authorized to work in the United States",
          disposition: "unknown",
          rationale: "No profile value resolved for needs_sponsorship, so the rule abstains.",
        }),
        req({ requirement: "work_authorization", quote: null, disposition: "unmet", rationale: "rank 2 < 3" }),
      ]),
    );
    for (const c of checks) {
      for (const text of [c.headline, c.detail ?? ""]) {
        expect(text).not.toMatch(/_|>=|<=|<|>|\brank\b|abstain|degree_level/);
      }
    }
    // A machine-worded headline falls back to the quoted words, or to a plain sentence with none.
    expect(checks[0]?.headline).toBe("1+ years of professional experience");
    expect(checks.find((c) => c.quote === null && c.state === "unmet")?.headline).toBe(
      "A requirement in the job",
    );
    expect(checks.find((c) => c.state === "unknown")?.detail).toBe("Your profile does not say.");
    expect(checks.find((c) => c.state === "unmet")?.detail).toBe("Your profile does not meet this.");
  });

  it("gives a met check no detail, and shortens the engine's years wording", () => {
    const [c] = checksOf(detail([req({ requirement: "At least 1 years of total experience", rationale: "Profile has 4 years." })]));
    expect(c?.headline).toBe("1+ years of experience");
    expect(c?.detail).toBeNull();
  });

  it("works with no saved text", () => {
    const [c] = checksOf(detail([req({ quote: "1+ years" })], null));
    expect(c?.span).toBeNull();
  });
});

describe("the list", () => {
  it("counts only what is there, and orders unmet, then unknown, then met", () => {
    const checks = checksOf(
      detail([
        req({ requirement: "A", disposition: "met" }),
        req({ requirement: "B", disposition: "unknown" }),
        req({ requirement: "C", disposition: "unmet" }),
        req({ requirement: "D", disposition: "met" }),
      ]),
    );
    expect(checkCountLine(checks)).toBe("1 not met, 1 to check, 2 met");
    expect(checksForList(checks).map((c) => c.headline)).toEqual(["C", "B", "A", "D"]);
    expect(checkCountLine([])).toBe("None found");
  });
});

describe("headlines of the engine's own wordings", () => {
  const headline = (requirement: string, quote: string | null = null) =>
    checksOf(
      {
        row: queueRow(),
        jd_body: quote ?? "",
        board_target: null,
        requirements: [
          { requirement, covered: false, rule: "r", disposition: "unknown", profile_field: null, quote, rationale: null },
        ],
      },
    )[0]?.headline;
  it("never says posting and never cuts a full sentence of the catalog", () => {
    expect(headline("The posting requires the applicant to be currently enrolled in a degree program")).toBe(
      "Currently enrolled in a degree program",
    );
    expect(headline("The posting restricts applicants to a graduating class")).toBe("Only for one graduating class");
    expect(headline("Must be authorized to work in the country the posting names")).toBe(
      "Must be authorized to work in the country the job names",
    );
  });
  it("says what the employer asked when the rule only names a kind of requirement", () => {
    expect(
      headline("Years of experience scoped to a specific skill or domain", "5+ years of embedded C"),
    ).toBe("5+ years of embedded C");
  });
});
