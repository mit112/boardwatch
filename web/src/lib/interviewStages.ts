/** Interview stages a move to `interviewing` may name (T397); the server's closed catalog. */
export const INTERVIEW_STAGES = [
  ["recruiter_screen", "Recruiter screen"],
  ["assessment", "Assessment"],
  ["technical", "Technical"],
  ["onsite", "Onsite"],
  ["final", "Final round"],
] as const;

/** A stage's label. A value this bundle does not know reads as itself. */
export function stageLabel(stage: string): string {
  return INTERVIEW_STAGES.find(([value]) => value === stage)?.[1] ?? stage;
}
