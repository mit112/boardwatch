import { useCallback, useEffect, useRef, useState } from "react";

import { getAnswers, getDetail } from "../api/client";
import type { Answers, QueueDetail, QueueResponse } from "../api/types";
import { errorMessage } from "../lib/errorMessage";

/** Walking past jobs must not ask for the text of each one. A job already asked for waits for nothing. */
const SETTLE_MS = 120;

export interface JobDetail {
  /** The open job's text and requirements, only while they are the open job's. */
  detail: QueueDetail | null;
  error: string | null;
  retry: () => void;
  answers: Answers | null;
  answersError: string | null;
}

/**
 * The text and requirements of the open job, and of the one after it, so that deciding on a job shows
 * the next one at once. Kept until the lists are read again.
 */
export function useJobDetail(data: QueueResponse | null, id: number | null, nextId: number | null): JobDetail {
  const kept = useRef<{ of: QueueResponse | null; asks: Map<number, Promise<QueueDetail>> }>({ of: null, asks: new Map() });
  const [shown, setShown] = useState<{ id: number; detail: QueueDetail } | null>(null);
  const [failed, setFailed] = useState<{ id: number; message: string } | null>(null);
  const [attempt, setAttempt] = useState(0);

  const ask = useCallback((postingId: number): Promise<QueueDetail> => {
    const { asks } = kept.current;
    const held = asks.get(postingId);
    if (held !== undefined) return held;
    const asked = getDetail(postingId);
    asks.set(postingId, asked);
    // A failure is not an answer: the next ask tries again.
    asked.catch(() => asks.delete(postingId));
    return asked;
  }, []);

  useEffect(() => {
    if (data === null || id === null) return;
    if (kept.current.of !== data) kept.current = { of: data, asks: new Map() };
    let live = true;
    let timer = 0;
    const read = () => {
      void ask(id)
        .then((detail) => {
          if (!live) return;
          setShown({ id, detail });
          setFailed(null);
          // After this one, so the job on screen never waits behind the next, and only on a job the
          // reader stays on.
          if (nextId !== null) {
            timer = window.setTimeout(() => {
              void ask(nextId).catch(() => undefined);
            }, SETTLE_MS);
          }
        })
        .catch((caught: unknown) => {
          if (live) setFailed({ id, message: errorMessage(caught, "Could not load this job.") });
        });
    };
    const first = kept.current.asks.size === 0;
    timer = window.setTimeout(read, first || kept.current.asks.has(id) ? 0 : SETTLE_MS);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [data, id, nextId, attempt, ask]);

  const [answers, setAnswers] = useState<Answers | null>(null);
  const [answersError, setAnswersError] = useState<string | null>(null);
  useEffect(() => {
    if (data === null || answers !== null) return;
    void getAnswers()
      .then((response) => {
        setAnswersError(null);
        setAnswers(response);
      })
      .catch((caught: unknown) => {
        setAnswersError(errorMessage(caught, "Your saved answers could not be read."));
      });
  }, [data, answers]);

  return {
    detail: shown?.id === id ? shown.detail : null,
    error: failed !== null && failed.id === id ? failed.message : null,
    retry: useCallback(() => {
      setFailed(null);
      setAttempt((n) => n + 1);
    }, []),
    answers,
    answersError,
  };
}
