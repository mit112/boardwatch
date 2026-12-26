import type { JobTier } from "../../api/types";
import { TIERS, knownTier } from "../../lib/tiers";

/** A job's tier in one word. Nothing for a job that has none. */
export function TierTag({ held }: { held: JobTier | null | undefined }) {
  const known = knownTier(held);
  return known === null ? null : <em data-tier={known.tier}>{TIERS[known.tier].label}</em>;
}
