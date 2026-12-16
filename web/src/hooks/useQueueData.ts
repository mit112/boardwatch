import { useCallback, useEffect, useRef, useState } from "react";

import { getQueue } from "../api/client";
import type { QueueResponse } from "../api/types";
import { TOKEN_EVENT, readWatermark, writeWatermark } from "../api/token";
import { errorMessage } from "../lib/errorMessage";

const POLL_MS = 30_000;

/** `moved` is a bulk move to or from Apply by hand: the row leaves THIS list for another one, so it
   is no owner verdict and moves no band cell — the refetch that follows puts it where it now is. */
export type Removal = "applied" | "skipped" | "reported" | "moved";

/** The frozen "new since last visit" set before the first response has arrived. A module constant
 *  so the identity is stable and no memo re-runs for a new empty set every render. */
const NOTHING_NEW: ReadonlySet<number> = new Set();

export interface QueueData {
  data: QueueResponse | null;
  setData: React.Dispatch<React.SetStateAction<QueueResponse | null>>;
  loadError: string | null;
  setLoadError: (next: string | null) => void;
  /** Rows taken off the lists optimistically; `adopt` empties it, because a fresh payload is the truth. */
  removed: Map<number, Removal>;
  setRemoved: React.Dispatch<React.SetStateAction<Map<number, Removal>>>;
  /** A newer response the poll found, held until the reader adopts it. */
  stashed: QueueResponse | null;
  newCount: number;
  /** Posting ids new since the last visit, computed once per page load. */
  newIds: ReadonlySet<number>;
  tokenNonce: number;
  setTokenNonce: React.Dispatch<React.SetStateAction<number>>;
  adopt: (response: QueueResponse) => void;
  refetch: () => void;
}

export function useQueueData(): QueueData {
  const [data, setData] = useState<QueueResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [removed, setRemoved] = useState<Map<number, Removal>>(new Map());
  const [stashed, setStashed] = useState<QueueResponse | null>(null);
  const [newCount, setNewCount] = useState(0);

  const knownIds = useRef<Set<number>>(new Set());

  /*
   * "NEW SINCE LAST VISIT", as posting ids: computed ONCE per page load and then frozen for the
   * life of the tab.
   *
   * Frozen is the REQUIREMENT, not an optimisation. The reader works down a list of 20-30 leads;
   * a set recomputed against a watermark the load had already advanced would empty the moment
   * anything re-fetched, and a set recomputed against a stale watermark would silently grow while
   * the page sat open. So the only thing that moves it is a RELOAD — the `refresh` button
   * re-enters `adopt` and the latch below leaves the set exactly as it is.
   *
   * State, so the facet memos can depend on it honestly, plus a one-way LATCH that says whether
   * it has been computed. The latch is a ref because it is read and written inside `adopt`, never
   * during render, and it is what makes "once" a property of this code rather than of the order
   * the fetches happen to land in.
   */
  const [newIds, setNewIds] = useState<ReadonlySet<number>>(NOTHING_NEW);
  const newIdsComputed = useRef(false);

  const adopt = useCallback((response: QueueResponse) => {
    /*
     * `review` is normalised ONCE, here, and never again — eight places downstream read it, five
     * of them as a bare `data.review.length`, and guarding each would be five chances to miss one.
     *
     * It needs normalising because `review` is newer than this page's oldest possible server: a
     * viewer that imported its Python before the lane split sends no `review` key at all. The
     * type says that cannot happen; `boardwatch web` says otherwise, serving this bundle from DISK
     * against the API it imported at STARTUP (D-360). Spreading `undefined` throws `not iterable`,
     * and that throw is inside a promise, so NO error boundary sees it — it lands in the `.catch`
     * below and paints a load-failure card that blames the transport and tells the reader to
     * re-open a URL, neither of which is true or would help.
     */
    // `manual` is newer still, and normalised here for the same reason.
    const normalised: QueueResponse = {
      ...response,
      review: response.review ?? [],
      manual: response.manual ?? [],
    };
    setData(normalised);
    // BOTH lanes. A lead that moves between them on a re-evaluation is not new, and counting it
    // as new would put a permanent "N new" nag on the page that refreshing never clears.
    // And Apply by hand: a job moved back out of it is not new either.
    knownIds.current = new Set(
      [...normalised.rows, ...normalised.review, ...(normalised.manual ?? [])].map(
        (row) => row.posting_id,
      ),
    );
    if (!newIdsComputed.current) {
      newIdsComputed.current = true;
      // BOTH lanes, exactly as `knownIds` above and as every row-level facet: a lead delivered
      // last night that landed in `review` is new work too, and a watermark taken from the apply
      // lane alone would stop advancing the night every new lead was held.
      const everyRow = [...normalised.rows, ...normalised.review];
      const runs = everyRow
        .map((row) => row.delivered_run_id)
        .filter((id): id is number => id != null);
      const watermark = readWatermark();
      // `null` — a first visit — marks NOTHING new. Marking all 392 would be a page that opens
      // shouting on the one load where the reader has no way to know it is wrong.
      setNewIds(
        new Set(
          watermark === null
            ? []
            : everyRow
                .filter((row) => row.delivered_run_id != null && row.delivered_run_id > watermark)
                .map((row) => row.posting_id),
        ),
      );
      // Advanced AFTER the set is computed, never before, or the comparison is against its own
      // answer. Skipped when no row carries a run at all, so a momentarily empty queue cannot
      // ratchet the watermark backwards.
      if (runs.length > 0) writeWatermark(Math.max(...runs));
    }
    setStashed(null);
    setNewCount(0);
    setRemoved(new Map());
  }, []);

  /*
   * Bumped when a credential is captured after load — the CLI's URL pasted into this open tab
   * (`api/token.ts`). The load below is keyed on it, so the page that is currently showing "Not
   * authorised. Re-open the URL the CLI printed" retries with the new bearer instead of asking
   * the reader to do again what they just did.
   */
  const [tokenNonce, setTokenNonce] = useState(0);
  useEffect(() => {
    const onToken = () => {
      setTokenNonce((current) => current + 1);
    };
    window.addEventListener(TOKEN_EVENT, onToken);
    return () => {
      window.removeEventListener(TOKEN_EVENT, onToken);
    };
  }, []);

  useEffect(() => {
    let live = true;
    void getQueue()
      .then((response) => {
        if (!live) return;
        // Cleared on success, not only set on failure: a retry that works must take the card down.
        setLoadError(null);
        adopt(response);
      })
      .catch((caught: unknown) => {
        if (live) setLoadError(errorMessage(caught, "Could not load the queue."));
      });
    return () => {
      live = false;
    };
  }, [adopt, tokenNonce]);

  /*
   * A background refresh NEVER re-orders the list or moves a row under the pointer. It stashes the
   * newer response and surfaces a quiet count; adopting it is the reader's decision.
   */
  useEffect(() => {
    const timer = window.setInterval(() => {
      void getQueue()
        .then((response) => {
          // `?? []` as above, and it matters more here: this `.catch` swallows deliberately, so
          // the same throw would kill the poll silently and "N new" would never appear again for
          // the life of the process.
          const fresh = [
            ...response.rows,
            ...(response.review ?? []),
            ...(response.manual ?? []),
          ].filter(
            (row) => !knownIds.current.has(row.posting_id),
          );
          if (fresh.length > 0) {
            setStashed(response);
            setNewCount(fresh.length);
          }
        })
        .catch(() => {
          /* A failed poll is not an error the reader has to act on; the next one retries. */
        });
    }, POLL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, []);

  /*
   * A skip leaves every list, so removing the rows is the whole story. A MOVE does not: the rows
   * land in another list, and which lane an un-manualled job returns to is the server's call
   * (`lane_decision`), so the page re-reads the queue once the write has landed AND the collapse
   * has run — after the collapse, or the timer would hide the rows again in the list they moved to.
   */
  const refetch = useCallback(() => {
    void getQueue()
      .then(adopt)
      .catch(() => {
        /* The write landed; a failed re-read leaves the rows hidden until the next refresh. */
      });
  }, [adopt]);

  return {
    data,
    setData,
    loadError,
    setLoadError,
    removed,
    setRemoved,
    stashed,
    newCount,
    newIds,
    tokenNonce,
    setTokenNonce,
    adopt,
    refetch,
  };
}
