import type { RequirementView, ReviewReason } from "../api/types";

/* ------------------------------------------------------------------------------------ reasons */

/**
 * Plain words for each review reason: `next` is the short line a list row carries, `detail` is the
 * sentence the detail pane gives. Exhaustive over the closed `ReviewReason` set, so a member added
 * server-side is a compile error here rather than a row that quietly says nothing.
 *
 * Each sentence says what we KNOW, never more. An abstain is worded as an abstain: "check", not
 * "failed". The two absences — nothing extracted, not evaluated — are worded as absences of ours.
 */
export const REASON_PLAIN: Record<ReviewReason, { next: string; detail: string }> = {
  shared_ad: {
    next: "Possible fake ad",
    detail:
      "The same ad was posted under five or more company names. Do not send personal details.",
  },
  dormant_board: {
    next: "Old job on an unused board",
    detail:
      "This job is old and the employer's job board has not been used since, so nobody may be reading applications. Check the employer's own site first.",
  },
  application_limit_reached: {
    next: "Employer's application limit reached",
    detail:
      "This employer limits how many of its jobs you can apply to. Better matches or your own applications use every place. Skip one of those and this job can come back, or move this one to apply by hand.",
  },
  eligibility_unconfirmed: {
    next: "Check work authorization or clearance",
    detail:
      "A work-authorization or clearance rule could not decide. That does not mean you are ineligible. Read the job text.",
  },
  experience_requirement: {
    next: "Check the experience requirement",
    detail:
      "The job asks for experience your profile does not confirm. You may meet it; the rules cannot tell.",
  },
  form_question_hard_stop: {
    next: "Form has a hard-stop question",
    detail:
      "The application form asks a citizenship or export-control question the job text never mentions. Read it before you apply.",
  },
  ineligible_verdict: {
    next: "Rules found a blocker",
    detail: "The rules found a blocker. The quote shows what they read.",
  },
  judged_ineligible_verdict: {
    next: "Independent review found a blocker",
    detail:
      "An independent read found a blocker that the rules did not. Read the quote and decide.",
  },
  no_requirements_found: {
    next: "No requirements found. Read the job",
    detail:
      "No requirements could be read from this text, so nothing was checked. That says nothing about the job.",
  },
  non_us_location: {
    next: "Location is outside the US",
    detail: "The location is outside the US.",
  },
  provider_employment_type: {
    next: "May not be full-time",
    detail:
      "The job board lists this as not full-time; the job text does not say. Check it.",
  },
  revised_since_build: {
    next: "Job changed after your résumé was built",
    detail:
      "The employer changed this job after your résumé was made. Read it and check the résumé still fits.",
  },
  role_gate_unmeasured: {
    next: "Role not checked: no role list set up",
    detail: "No role list is set up, so the title was not read. That is not a judgement about the role.",
  },
  role_unconfirmed: {
    next: "Not sure it is your kind of job",
    detail:
      "The role check would not call this title the kind of job you asked for. It is not a veto; the job may suit you.",
  },
  role_vetoed: {
    next: "Not the kind of job you asked for",
    detail: "The role check ruled this title out. The detail below says which words matched.",
  },
  seniority_above_band: {
    next: "Title may be above your target level",
    detail: "The title reads as more senior than your target level.",
  },
  seniority_judged_above_band: {
    next: "Description reads senior",
    detail:
      "The title looks right, but the description reads as a more senior role, a specialty, or a kind of work you ruled out. Read it before applying.",
  },
  unevaluated: {
    next: "Not evaluated yet",
    detail: "Nothing has checked this job yet. A later run may.",
  },
};

/* ------------------------------------------------------------------------------- requirements */

/*
 * Four states, never folded. The wire carries `covered: boolean`, which is `disposition === "met"`
 * and therefore reads `unknown` as NOT covered — and the pane used to list those under "Missing".
 * An unknown is not an unmet: it means the rule could not decide (the profile has no value, or the
 * text was ambiguous). The `disposition` is on the wire next to it and is what is read here.
 */
export type RequirementState = "satisfied" | "unmet" | "unconfirmed" | "not_assessed";

/**
 * An entry is ELIGIBILITY evidence when it carries a rule or a disposition. An entry with neither
 * is a résumé KEYWORD (`covered` = "appears in the master résumé"), which is a different question
 * with a different answer and must never be listed beside the requirements as if it were one.
 */
export function isEligibilityEntry(item: RequirementView): boolean {
  return item.rule !== null || item.disposition !== null;
}

export function requirementState(item: RequirementView): RequirementState {
  switch (item.disposition) {
    case "met":
      return "satisfied";
    case "unmet":
      return "unmet";
    case "unknown":
      return "unconfirmed";
    default:
      // No disposition on an eligibility entry: nothing was assessed. Deliberately NOT `covered`.
      return "not_assessed";
  }
}

export interface ClassifiedRequirements {
  satisfied: RequirementView[];
  unmet: RequirementView[];
  unconfirmed: RequirementView[];
  notAssessed: RequirementView[];
  /** Résumé keywords the posting uses that the master résumé contains. */
  keywordsPresent: RequirementView[];
  /** Résumé keywords the posting uses that the master résumé does not contain. */
  keywordsAbsent: RequirementView[];
}

export function classifyRequirements(items: readonly RequirementView[]): ClassifiedRequirements {
  const out: ClassifiedRequirements = {
    satisfied: [],
    unmet: [],
    unconfirmed: [],
    notAssessed: [],
    keywordsPresent: [],
    keywordsAbsent: [],
  };
  for (const item of items) {
    if (!isEligibilityEntry(item)) {
      (item.covered ? out.keywordsPresent : out.keywordsAbsent).push(item);
      continue;
    }
    const state = requirementState(item);
    if (state === "satisfied") out.satisfied.push(item);
    else if (state === "unmet") out.unmet.push(item);
    else if (state === "unconfirmed") out.unconfirmed.push(item);
    else out.notAssessed.push(item);
  }
  return out;
}
