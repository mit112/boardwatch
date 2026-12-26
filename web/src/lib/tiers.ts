import type { JobTier, Tier, TierReason } from "../api/types";

/*
 * The words for the tiers. Which tier a job is in, and why, is the server's answer
 * (`rank/job_tiers.py`); nothing here decides it again.
 */

export const TIERS: Record<Tier, { label: string; note: string }> = {
  gold: { label: "Gold", note: "New-grad jobs at top employers, cleared for you and new. Apply right away." },
  silver: { label: "Silver", note: "One thing short of gold. Apply this week." },
  bronze: { label: "Bronze", note: "The rest. Apply when there is time." },
  staffing: { label: "Staffing", note: "Staffing and consulting firms, kept out of the other three." },
};

/** `short` names the reason in a list of choices; `line` says it on the job itself. */
export const REASONS: Record<TierReason, { tier: Tier; short: string; line: string }> = {
  new_grad_top: { tier: "gold", short: "New grad, top employer, new", line: "New-grad job at a top employer, and new" },
  top_a_year: { tier: "silver", short: "Top employer, asks for a year", line: "Top employer, and the ad asks for about a year of experience" },
  new_grad_top_older: { tier: "silver", short: "Gold, but older than 2 weeks", line: "New-grad job at a top employer, more than 2 weeks old" },
  new_grad_smaller: { tier: "silver", short: "New grad, smaller company", line: "New-grad job at a smaller company" },
  top_no_level: { tier: "silver", short: "Top employer, no level stated", line: "Top employer, and the ad states no level" },
  top_no_level_older: { tier: "bronze", short: "Top employer, no level, older than 30 days", line: "Top employer, no level stated, more than 30 days old" },
  top_higher_level: { tier: "bronze", short: "Top employer, level 2 or higher in the title", line: "Top employer, but the title names level 2 or higher" },
  new_grad_no_record: { tier: "bronze", short: "New grad, no visa record", line: "New-grad job at a company with no visa record we found" },
  not_judged: { tier: "bronze", short: "Not read by the second review yet", line: "The second review has not read this job yet" },
  in_doubt: { tier: "bronze", short: "A check holds it", line: "One of our checks holds this job, or speaks against it" },
  own_ad_rejected: { tier: "bronze", short: "The employer's own ad does not fit you", line: "The employer's own ad for this job asks for something you do not have" },
  other: { tier: "bronze", short: "Everything else", line: "Neither a new-grad job nor a top employer" },
  staffing: { tier: "staffing", short: "Staffing or consulting firm", line: "Staffing or consulting firm" },
};

export const TIER_ORDER = Object.keys(TIERS) as Tier[];
export const reasonsOf = (tier: Tier): TierReason[] =>
  (Object.keys(REASONS) as TierReason[]).filter((reason) => REASONS[reason].tier === tier);

/** What the job says about its tier. A server newer than this page may name one it does not know. */
export const tierLine = ({ reason }: JobTier): string | null => (Object.hasOwn(REASONS, reason) ? REASONS[reason].line : null);
export const knownTier = (held: JobTier | null | undefined): JobTier | null =>
  held != null && Object.hasOwn(TIERS, held.tier) ? held : null;
