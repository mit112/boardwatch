import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getQueue } from "../api/client";
import { TOKEN_EVENT } from "../api/token";
import type { QueueResponse } from "../api/types";
import { errorMessage } from "../lib/errorMessage";

const POLL_MS = 30_000;

/** `moved` leaves this list for another one: the answer read after the write says which. */
export type Removal = "applied" | "skipped" | "reported" | "moved";

export interface QueueData {
  data: QueueResponse | null;
  /** When `data` was read. The server counts a job's days since posting at that moment. */
  readAt: Date;
  setData: React.Dispatch<React.SetStateAction<QueueResponse | null>>;
  loadError: string | null;
  /** Load again after a failure. */
  retry: () => void;
  /** Jobs taken off the lists before the server has answered. */
  removed: ReadonlyMap<number, Removal>;
  setRemoved: React.Dispatch<React.SetStateAction<ReadonlyMap<number, Removal>>>;
  /** Jobs to apply to that the server has and this page does not show yet. */
  newCount: number;
  /** Bumped when a credential arrives late. */
  tokenNonce: number;
  refetch: () => void;
  /** Call before a write; call what it returns once the server has answered, either way. */
  startWrite: () => () => void;
}

const listed = (queue: QueueResponse): number[] =>
  [...queue.rows, ...queue.review, ...(queue.manual ?? [])].map((row) => row.posting_id);

export function useQueueData(): QueueData {
  const [data, setData] = useState<QueueResponse | null>(null);
  const [readAt, setReadAt] = useState(() => new Date());
  const [loadError, setLoadError] = useState<string | null>(null);
  const [removed, setRemoved] = useState<ReadonlyMap<number, Removal>>(new Map());
  const [newCount, setNewCount] = useState(0);
  const knownIds = useRef<ReadonlySet<number>>(new Set());

  /*
   * An answer is believed only when it was ASKED FOR after the last write landed. One asked for
   * earlier can still list a job that has just been skipped, and taking it would put that job back
   * on the screen, or drop one that an Undo has just brought back.
   */
  const pending = useRef(0);
  const asks = useRef(0);
  const oldestGood = useRef(0);
  const wanted = useRef(false);
  const ask = useCallback(() => {
    asks.current += 1;
    const mine = asks.current;
    const good = () => pending.current === 0 && mine >= oldestGood.current;
    return getQueue().then((response) => ({ response, good }));
  }, []);

  const adopt = useCallback((response: QueueResponse) => {
    /*
     * `review` and `manual` are newer than the oldest server this page can meet: `boardwatch web`
     * serves this bundle from DISK against the API it imported at STARTUP (D-360). Filled in once,
     * here.
     */
    const whole = { ...response, review: response.review ?? [], manual: response.manual ?? [] };
    knownIds.current = new Set(listed(whole));
    setData(whole);
    setReadAt(new Date());
    setNewCount(0);
    setRemoved(new Map());
  }, []);

  /** Read the lists until an answer may be believed. `live` says whether anybody still waits for it. */
  const read = useCallback(
    (live: () => boolean): Promise<void> => {
      const once = (): Promise<void> =>
        ask().then(({ response, good }) => {
          if (!live()) return;
          if (good()) adopt(response);
          else if (pending.current > 0) wanted.current = true; // the write under way asks when it lands
          else return once();
        });
      return once();
    },
    [ask, adopt],
  );

  /* The jobs may land in another list, and only the server knows which, so the queue is read again. */
  const refetch = useCallback(() => {
    void read(() => true).catch(() => {
      /* The write landed; the jobs stay hidden until the next read. */
    });
  }, [read]);

  const startWrite = useCallback(() => {
    pending.current += 1;
    let open = true;
    return () => {
      if (!open) return;
      open = false;
      pending.current -= 1;
      oldestGood.current = asks.current + 1;
      if (wanted.current && pending.current === 0) {
        wanted.current = false;
        refetch();
      }
    };
  }, [refetch]);

  const [tokenNonce, setTokenNonce] = useState(0);
  const retry = useCallback(() => {
    setLoadError(null);
    setTokenNonce((nonce) => nonce + 1);
  }, []);
  useEffect(() => {
    // The CLI's URL pasted into this open tab brings a new credential: load with it.
    window.addEventListener(TOKEN_EVENT, retry);
    return () => {
      window.removeEventListener(TOKEN_EVENT, retry);
    };
  }, [retry]);

  useEffect(() => {
    let live = true;
    void read(() => live).catch((caught: unknown) => {
      if (live) setLoadError(errorMessage(caught, "Could not load the queue."));
    });
    return () => {
      live = false;
    };
  }, [read, tokenNonce]);

  /* The poll never changes the list. It counts what is new, and the reader decides when to see it. */
  useEffect(() => {
    const timer = window.setInterval(() => {
      void ask()
        .then(({ response, good }) => {
          if (!good()) return;
          const toApply = [...response.rows, ...(response.manual ?? [])];
          setNewCount(toApply.filter((row) => !knownIds.current.has(row.posting_id)).length);
        })
        .catch(() => {
          /* The next one tries again. */
        });
    }, POLL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [ask]);

  return useMemo(
    () => ({ data, readAt, setData, loadError, retry, removed, setRemoved, newCount, tokenNonce, refetch, startWrite }),
    [data, readAt, loadError, retry, removed, newCount, tokenNonce, refetch, startWrite],
  );
}
