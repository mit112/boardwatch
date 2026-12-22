import { useCallback, useEffect, useMemo, useState } from "react";

import { getApplied } from "../api/client";
import type { AppliedRow } from "../api/types";
import { SUBMITTED_STATUSES, countRecorded } from "../lib/progress";

/**
 * How many applications were recorded today, or null while the history is not known. What this
 * visit recorded is added only after the server said yes, so a failed write never moves it.
 */
export function useAppliedToday(tokenNonce: number): {
  today: number | null;
  noteRecorded: (postingId: number, recorded: boolean) => void;
} {
  const [history, setHistory] = useState<readonly AppliedRow[] | null>(null);
  const [here, setHere] = useState<ReadonlyMap<number, string | null>>(new Map());
  useEffect(() => {
    let live = true;
    void getApplied()
      .then((response) => {
        if (live) setHistory(response.rows);
      })
      .catch(() => {
        /* A count, not the work: the jobs load and are decided without it. */
      });
    return () => {
      live = false;
    };
  }, [tokenNonce]);

  const noteRecorded = useCallback((postingId: number, recorded: boolean) => {
    setHere((current) => new Map(current).set(postingId, recorded ? new Date().toISOString() : null));
  }, []);

  const today = useMemo(() => {
    if (history === null) return null;
    // This visit's own word on a job replaces what the history said of it.
    const before = history.filter((row) => row.posting_id === null || !here.has(row.posting_id));
    const now = [...here.values()].flatMap((at) => (at === null ? [] : [{ status: SUBMITTED_STATUSES[0] ?? "", submitted_at: at }]));
    return countRecorded([...before, ...now]).today;
  }, [history, here]);
  return { today, noteRecorded };
}
