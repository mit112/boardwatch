import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getApplied } from "../api/client";
import type { AppliedHistoryResponse, QueueRow } from "../api/types";
import type { SessionEnd } from "../components/ApplySession";
import { PANE_ID } from "../components/DetailPane";
import type { RecordedState } from "../components/QueueSummary";
import { SUBMITTED_STATUSES, countRecorded } from "../lib/progress";

/** How long the summary waits for the application history before it says it could not read it and
 *  offers a retry. The page never waits on it: jobs load and work with or without the count. */
const APPLIED_TIMEOUT_MS = 12_000;

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => {
      reject(new Error("timed out"));
    }, ms);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (error: unknown) => {
        window.clearTimeout(timer);
        reject(error instanceof Error ? error : new Error("failed"));
      },
    );
  });
}

export type AppliedState =
  | { kind: "loading" }
  | { kind: "ready"; data: AppliedHistoryResponse }
  | { kind: "failed" };

/** An apply session: optional, with no goal until the person chooses a batch. `count` is
 *  applications CONFIRMED recorded this session — a failed write never moves it. */
export interface Session {
  batch: number | null;
  count: number;
}

/** The workspace's own acknowledgement after "Record application" when no session is running. */
export interface RecordedPanelState {
  row: QueueRow;
  nextId: number | null;
  /** True until the server has confirmed the write; the panel says "recording", not "recorded". */
  pending: boolean;
  undo: () => void;
}

/** What the apply-session hook reads from the rest of the page. */
export interface ApplySessionInput {
  /** The open posting from the URL, or `null`. */
  selected: number | null;
  /** THE VISIBLE ORDER, which a session walks. */
  navList: readonly QueueRow[];
  /** Bumped when a credential arrives late; the history load is keyed on it. */
  tokenNonce: number;
  openLead: (postingId: number | null) => void;
  setActiveId: (postingId: number | null) => void;
}

export interface ApplySession {
  applied: AppliedState;
  retryApplied: () => void;
  confirmed: ReadonlyMap<number, string>;
  setConfirmed: React.Dispatch<React.SetStateAction<ReadonlyMap<number, string>>>;
  recordedState: RecordedState;
  session: Session | null;
  /** Mirrors the state so a write's `.then` reads the session as it is NOW. */
  sessionRef: React.RefObject<Session | null>;
  setSession: (next: Session | null) => void;
  sessionEnd: SessionEnd | null;
  setSessionEnd: React.Dispatch<React.SetStateAction<SessionEnd | null>>;
  recordedPanel: RecordedPanelState | null;
  setRecordedPanel: React.Dispatch<React.SetStateAction<RecordedPanelState | null>>;
  recordedPanelRef: React.RefObject<RecordedPanelState | null>;
  returnPrompt: QueueRow | null;
  setReturnPrompt: React.Dispatch<React.SetStateAction<QueueRow | null>>;
  pendingApplyRef: React.RefObject<{ row: QueueRow; left: boolean } | null>;
  noteApplyOpened: (row: QueueRow) => void;
  openAndFocus: (postingId: number) => void;
  startSession: () => void;
  endSession: () => void;
}

export function useApplySession({
  selected,
  navList,
  tokenNonce,
  openLead,
  setActiveId,
}: ApplySessionInput): ApplySession {
  /*
   * THE APPLICATION HISTORY, for the summary's "recorded today / past 7 days". Read once, with a
   * deadline: the page never waits on it, because jobs are the work and this is a count. On a
   * failure or a timeout the summary says so and offers a retry instead of loading forever.
   *
   * `confirmed` is what THIS visit has recorded, keyed by posting and added only AFTER the server
   * said yes (see `act`) — so a failed write can never inflate it. An entry whose posting the
   * history already lists as submitted is not counted twice.
   */
  const [applied, setApplied] = useState<AppliedState>({ kind: "loading" });
  const [appliedAttempt, setAppliedAttempt] = useState(0);
  const [confirmed, setConfirmed] = useState<ReadonlyMap<number, string>>(() => new Map());
  useEffect(() => {
    let live = true;
    void withTimeout(getApplied(), APPLIED_TIMEOUT_MS)
      .then((data) => {
        if (live) setApplied({ kind: "ready", data });
      })
      .catch(() => {
        if (live) setApplied({ kind: "failed" });
      });
    return () => {
      live = false;
    };
  }, [appliedAttempt, tokenNonce]);
  const retryApplied = useCallback(() => {
    setApplied({ kind: "loading" });
    setAppliedAttempt((current) => current + 1);
  }, []);

  const recordedState: RecordedState = useMemo(() => {
    const entries = [...confirmed].map(([postingId, at]) => ({ postingId, at }));
    if (applied.kind === "loading") return { kind: "loading" };
    if (applied.kind === "failed") {
      return { kind: "failed", sessionOnly: entries.length };
    }
    // Only postings the history ALREADY counts as submitted: a withdrawn attempt on the same
    // posting is not a record, and recording it again is a new application that must count.
    const already = new Set(
      applied.data.rows
        .filter((row) => row.posting_id !== null && SUBMITTED_STATUSES.includes(row.status))
        .map((row) => row.posting_id),
    );
    const fresh = entries
      .filter((entry) => !already.has(entry.postingId))
      .map((entry) => ({ status: "applied", submitted_at: entry.at }));
    const counted = countRecorded([...applied.data.rows, ...fresh]);
    return { kind: "ready", today: counted.today, week: counted.week };
  }, [applied, confirmed]);

  /*
   * THE APPLY SESSION. Optional, and off until the person starts it. A ref mirrors the state so a
   * write's `.then` — which runs long after the render that created it — reads the session as it
   * is NOW, not as it was when the button was pressed.
   */
  const [session, setSessionState] = useState<Session | null>(null);
  const sessionRef = useRef<Session | null>(null);
  const setSession = useCallback((next: Session | null) => {
    sessionRef.current = next;
    setSessionState(next);
  }, []);
  const [sessionEnd, setSessionEnd] = useState<SessionEnd | null>(null);
  /* The workspace's own acknowledgement after "Record application" when NO session is running:
     the job has left the list, so the workspace says what just happened and what comes next. */
  const [recordedPanel, setRecordedPanel] = useState<RecordedPanelState | null>(null);
  const wantsPaneFocus = useRef(false);
  /* The panel as the last render left it, for the Undo that outlives it: once the panel is gone
     the reader has moved on, and an Undo from the toast must not drag them back. */
  const recordedPanelRef = useRef<typeof recordedPanel>(null);
  const [focusRequests, setFocusRequests] = useState(0);

  /*
   * "Did you apply?" on return. An apply page opened from here — `o`, or a click on an apply link
   * — arms `pendingApply`; this TAB then has to be hidden and shown again before the question is
   * put. Visibility and never window focus: switching to another application and back blurs and
   * focuses the window without the reader having gone near the apply page, and a link
   * middle-clicked into a background tab is asked about only once the reader has actually gone to
   * it and come back. A ref, because it is written in handlers and read in DOM listeners and
   * nothing renders from it; the prompt itself is state.
   */
  const pendingApply = useRef<{ row: QueueRow; left: boolean } | null>(null);
  const [returnPrompt, setReturnPrompt] = useState<QueueRow | null>(null);
  const noteApplyOpened = useCallback((row: QueueRow) => {
    pendingApply.current = { row, left: false };
  }, []);
  useEffect(() => {
    const onLeave = () => {
      if (pendingApply.current !== null) pendingApply.current.left = true;
    };
    const onReturn = () => {
      const pending = pendingApply.current;
      if (pending === null || !pending.left) return;
      pendingApply.current = null;
      setReturnPrompt(pending.row);
    };
    const onVisibility = () => {
      if (document.visibilityState === "hidden") onLeave();
      else onReturn();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  /** Open a job and put the cursor in its workspace. Not on a write control: a held Enter must
   *  never reach "Record application" of a job nobody has read yet. */
  const openAndFocus = useCallback(
    (postingId: number) => {
      wantsPaneFocus.current = true;
      openLead(postingId);
      // Guarantees a render, and so a run of the effect below, even when nothing else changes.
      setFocusRequests((count) => count + 1);
    },
    [openLead],
  );
  /*
   * A timer cannot do this: when the pane is swapped (the recorded panel is dismissed and the
   * workspace comes back) it fires first, focuses the panel that is about to be replaced, and
   * leaves focus on `<body>` (SC 2.4.3). So the request is a flag, honoured by the first render
   * after it that has the pane on screen.
   */
  useEffect(() => {
    recordedPanelRef.current = recordedPanel;
  });
  useEffect(() => {
    if (!wantsPaneFocus.current) return;
    const pane = document.getElementById(PANE_ID);
    if (pane === null) return;
    wantsPaneFocus.current = false;
    pane.focus();
  }, [focusRequests, selected, recordedPanel]);

  const startSession = useCallback(() => {
    const first = navList[0];
    if (first === undefined) return;
    if (sessionRef.current === null) setSession({ batch: null, count: 0 });
    setSessionEnd(null);
    setRecordedPanel(null);
    setActiveId(first.posting_id);
    openAndFocus(first.posting_id);
  }, [navList, setSession, openAndFocus, setActiveId]);

  const endSession = useCallback(() => {
    setSession(null);
    setSessionEnd(null);
  }, [setSession]);

  return {
    applied,
    retryApplied,
    confirmed,
    setConfirmed,
    recordedState,
    session,
    sessionRef,
    setSession,
    sessionEnd,
    setSessionEnd,
    recordedPanel,
    setRecordedPanel,
    recordedPanelRef,
    returnPrompt,
    setReturnPrompt,
    pendingApplyRef: pendingApply,
    noteApplyOpened,
    openAndFocus,
    startSession,
    endSession,
  };
}
