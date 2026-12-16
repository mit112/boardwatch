import { render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getFastRejections: vi.fn() }));

import { getFastRejections } from "../api/client";
import type { FastRejections as FastRejectionsData } from "../api/types";
import { FastRejections } from "../components/FastRejections";

/*
 * T400: the "Rejected within two days" panel. Every expected line is read off the
 * fixture by hand. The wording is the ticket's: "possible unstated requirement", never a verdict.
 */

const WA = "work_authorization.needs_sponsorship";

function report(over: Partial<FastRejectionsData> = {}): FastRejectionsData {
  return {
    window_hours: 48,
    wording: "possible unstated requirement",
    listed: 3,
    with_evaluation: 2,
    without_evaluation: 1,
    historical_evaluation: 1,
    families: [{ family: "work_authorization", rejections: 1 }],
    rows: [
      {
        application_id: 7,
        posting_id: 11,
        title: "SWE",
        company: "Acme",
        hours_to_rejection: 30,
        evaluation: "historical",
        abstains: [
          {
            rule_id: "work_authorization:needs_sponsorship",
            family: "work_authorization",
            requiredness: "required",
            missing_fact: WA,
            reason: `missing_profile_field:${WA}`,
          },
          {
            rule_id: "clearance:active",
            family: "clearance",
            requiredness: "preferred",
            missing_fact: null,
            reason: null,
          },
        ],
      },
      {
        application_id: 9,
        posting_id: 12,
        title: "SRE",
        company: "Beta",
        hours_to_rejection: 12.25,
        evaluation: "current",
        abstains: [],
      },
      {
        application_id: 8,
        posting_id: null,
        title: null,
        company: null,
        hours_to_rejection: 5,
        evaluation: null,
        abstains: [],
      },
    ],
    ...over,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

it("lists each fast rejection with the rules that abstained, never as a verdict", async () => {
  vi.mocked(getFastRejections).mockResolvedValue(report());
  render(<FastRejections />);
  const section = await screen.findByRole("region", { name: "Rejected within two days" });
  // One short sentence at rest; the longer one, with the wording, is in "How this is counted".
  expect(
    within(section).getByText("An answer that fast usually comes from an automated screen."),
  ).toBeDefined();
  expect(
    within(section).getByText(
      "3 applications were rejected within 48 h of submitting. Each is shown with the rules that could not decide on its job: a possible unstated requirement, never a verdict. If one names a fact you can state, add it to your profile.",
    ),
  ).toBeDefined();
  expect(
    within(section)
      .getByRole("list", { name: "Abstaining rule families" })
      .textContent,
  ).toBe("work_authorization abstained on 1 of 2");
  expect(
    within(section).getByText(
      "1 has no evaluation of the version sent and is not in the counts.",
    ),
  ).toBeDefined();
  // Group D follow-up 17: the family counts mix current and historical evaluations.
  expect(
    within(section).getByText(
      "1 of the 2 evaluations is historical: made with an earlier profile or rules catalog.",
    ),
  ).toBeDefined();
  const rows = within(section).getByRole("list", { name: "Fast rejections by application" });
  const items = Array.from(rows.querySelectorAll(":scope > li"));
  expect(items).toHaveLength(3);
  expect(items[0]?.textContent).toBe(
    "Acme — SWE30.0 hStored evaluation, not the current one" +
      "work_authorization:needs_sponsorship (required): missing fact work_authorization.needs_sponsorship" +
      "clearance:active (preferred): no reason recorded",
  );
  expect(items[1]?.textContent).toBe(
    "Beta — SRE12.3 hCurrent evaluationNo rule abstained on this job.",
  );
  // "No evaluation of the version sent" is true of most rows, so a row does not repeat it: the
  // closed "How this is counted" says how many have none.
  expect(items[2]?.textContent).toBe(
    "Job not recorded5.0 h",
  );
});

it("says so when nothing was rejected that fast", async () => {
  vi.mocked(getFastRejections).mockResolvedValue(
    report({
      listed: 0,
      with_evaluation: 0,
      without_evaluation: 0,
      historical_evaluation: 0,
      families: [],
      rows: [],
    }),
  );
  render(<FastRejections />);
  const section = await screen.findByRole("region", { name: "Rejected within two days" });
  expect(section.textContent).toContain(
    "No application was rejected within 48 h of submitting.",
  );
  expect(within(section).queryByRole("list")).toBeNull();
});

it("says so when the list cannot be loaded", async () => {
  vi.mocked(getFastRejections).mockRejectedValue(new Error("503 from /api/fast-rejections"));
  render(<FastRejections />);
  expect(await screen.findByText("Fast rejections could not be loaded.")).toBeDefined();
});
