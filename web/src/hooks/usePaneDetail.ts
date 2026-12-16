import { useCallback, useEffect, useRef, useState } from "react";

import { getAnswers, getDetail } from "../api/client";
import type { Answers, QueueDetail, QueueResponse, QueueRow } from "../api/types";
import { FOLLOW_UP_INPUT_ID, SIDE_BY_SIDE } from "../components/DetailPane";
import { FILTER_INPUT_ID } from "../components/QueueToolbar";
import { errorMessage } from "../lib/errorMessage";
import type { RouteParams } from "./useHashRoute";
import { useMediaQuery } from "./useMediaQuery";

/*
 * The cursor, put back on a lead's row after its pane closes — looked up by POSTING ID at the
 * moment it is needed, never remembered as an element.
 *
 * A remembered element is the bug this replaces. `DetailPane` captured `document.activeElement`
 * when it mounted and refocused it on unmount, which restores nothing unless the cursor was on the
 * trigger row at that instant: opening a lead assigns `window.location.hash`, a fragment navigation
 * resolving to no element, and a browser answers that by moving focus to the body. So the pane
 * captured `<body>` and dutifully put it back (D-348 measured exactly that, and ruled out `inert`
 * by stripping it and reproducing anyway). An id survives all of it, including a row element that
 * was re-rendered or moved lists while the pane was up.
 *
 * Deferred a tick because the row is not reachable until React has committed the close: below `lg`
 * the list behind the sheet is `inert`, and `.focus()` inside an inert subtree does nothing.
 * Falls back to the filter box when the lead is no longer listed — the row can be gone (marked
 * applied, filtered out), and `<body>` is where a keyboard reader gets stranded.
 */
export function focusRow(postingId: number): void {
  window.setTimeout(() => {
    const row = document.querySelector<HTMLElement>(`[data-row-id="${String(postingId)}"]`);
    if (row === null) document.getElementById(FILTER_INPUT_ID)?.focus();
    else row.focus();
  }, 0);
}

/** What the open-job hook reads from the rest of the page. */
export interface PaneDetailInput {
  data: QueueResponse | null;
  /** The `lead` in the URL: the posting whose pane is open, or `null`. */
  selected: number | null;
  setRouteParams: (patch: Partial<RouteParams>) => void;
  /** Told whether the narrow-tier sheet is open, so `App` can inert the header behind it. */
  onSheet: (open: boolean) => void;
}

export interface PaneDetail {
  openLead: (postingId: number | null) => void;
  detail: QueueDetail | null;
  setDetail: React.Dispatch<React.SetStateAction<QueueDetail | null>>;
  /** The detail, only while it belongs to the open lead. */
  shownDetail: QueueDetail | null;
  shownError: string | null;
  detailLoading: boolean;
  answers: Answers | null;
  /** Why the saved answers could not be read, or `null`. */
  answersError: string | null;
  /** Ask for the open job's detail again after it failed. */
  retryDetail: () => void;
  leadKnown: boolean;
  focusFollowUp: (row: QueueRow) => void;
  sideBySide: boolean;
  sheetOpen: boolean;
}

export function usePaneDetail({
  data,
  selected,
  setRouteParams,
  onSheet,
}: PaneDetailInput): PaneDetail {
  const openLead = useCallback(
    (postingId: number | null) => {
      setRouteParams({ lead: postingId });
    },
    [setRouteParams],
  );

  /*
   * Both are keyed by the posting they describe, and the render reads them through `shownDetail` /
   * `shownError` below. `selected` is now driven by the URL, so it can change without going
   * through a click handler — a back button, a pasted link — and clearing these in an effect keyed
   * on it would be a setState synchronised into an effect body, which is the cascading render the
   * lint rule rejects. Comparing the id costs nothing and cannot go stale.
   */
  const [detail, setDetail] = useState<QueueDetail | null>(null);
  const [detailError, setDetailError] = useState<{ id: number; message: string } | null>(null);
  const [answers, setAnswers] = useState<Answers | null>(null);
  const [answersError, setAnswersError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const retryDetail = useCallback(() => {
    setDetailError(null);
    setAttempt((current) => current + 1);
  }, []);

  /* Whether the `lead` in the URL is a posting this queue actually holds. `false` while the queue
     is still loading, when every id is unknown. */
  const leadKnown =
    data !== null &&
    selected !== null &&
    [...data.rows, ...data.review, ...(data.manual ?? [])].some(
      (row) => row.posting_id === selected,
    );

  useEffect(() => {
    // Not until the lead is known to be ON the page: a stale `lead` in the URL must not spend a
    // request on a posting the queue does not hold, and the effect below drops it instead.
    if (selected === null || !leadKnown) return;
    let live = true;
    void getDetail(selected)
      .then((response) => {
        if (live) setDetail(response);
      })
      .catch((caught: unknown) => {
        if (live) {
          setDetailError({ id: selected, message: errorMessage(caught, "Could not load this lead.") });
        }
      });
    return () => {
      live = false;
    };
  }, [selected, leadKnown, attempt]);

  useEffect(() => {
    if (selected === null || answers !== null) return;
    void getAnswers()
      .then((response) => {
        setAnswersError(null);
        setAnswers(response);
      })
      .catch((caught: unknown) => {
        /* Not a page failure, but never an endless "Loading" either. */
        setAnswersError(errorMessage(caught, "Your saved answers could not be read."));
      });
  }, [selected, answers]);

  const shownDetail = detail !== null && detail.row.posting_id === selected ? detail : null;
  const shownError =
    detailError !== null && detailError.id === selected ? detailError.message : null;
  const detailLoading = selected !== null && shownDetail === null && shownError === null;

  /*
   * `f` on a row: open the lead and put the cursor in the pane's date input. It never writes a
   * date — see `QueueTable`'s key handler for why a blind one would be a guess.
   *
   * A ref plus an effect rather than a focus call here, because the pane's detail is FETCHED: at
   * the moment this runs the input does not exist yet on any lead but the open one. The ref is
   * written in an event handler and read in an effect, never during render.
   */
  const followUpFocus = useRef<number | null>(null);
  const focusFollowUp = useCallback(
    (row: QueueRow) => {
      if (selected === row.posting_id) {
        const input = document.getElementById(FOLLOW_UP_INPUT_ID);
        if (input !== null) {
          input.focus();
          return;
        }
        // The lead is open but its detail is still IN FLIGHT, so there is no input yet. Recording
        // the id lands the cursor when it arrives; `?.focus()` on nothing dropped the keystroke.
        followUpFocus.current = row.posting_id;
        return;
      }
      followUpFocus.current = row.posting_id;
      openLead(row.posting_id);
    },
    [selected, openLead],
  );

  /*
   * The record is for ONE keystroke on ONE lead, and two paths used to outlive it: a detail load
   * that FAILED (the success effect below was the only place that cleared it) and the reader
   * opening some other lead. Either left an id armed, so a later CLICK on that first lead pulled
   * the cursor off the list and into the date input — exactly what the effect below exists to
   * prevent. Cleared whenever the open lead is not the recorded one, and whenever that lead's
   * detail came back an error.
   */
  useEffect(() => {
    if (followUpFocus.current !== selected || shownError !== null) followUpFocus.current = null;
  }, [selected, shownError]);

  /*
   * The other half of `f`: the pane's detail arrives asynchronously, so the input the keystroke
   * asked for does not exist until this lands. Keyed on `shownDetail` and guarded on the id the
   * keystroke recorded, so a pane opened by a CLICK never steals the cursor off the list.
   */
  useEffect(() => {
    if (followUpFocus.current === null || shownDetail === null) return;
    if (shownDetail.row.posting_id !== followUpFocus.current) return;
    followUpFocus.current = null;
    document.getElementById(FOLLOW_UP_INPUT_ID)?.focus();
  }, [shownDetail]);

  /*
   * A `lead` the page cannot show — a stale bookmark, or a lead applied to since the link was sent
   * — is dropped from the URL rather than left to open a pane on a posting in neither lane. Runs
   * only once the queue has loaded: before that, EVERY id is unknown.
   */
  useEffect(() => {
    if (data === null || selected === null || leadKnown) return;
    setRouteParams({ lead: null });
  }, [data, selected, leadKnown, setRouteParams]);

  /*
   * Below `lg` the detail pane is an opaque full-screen sheet, so it is a modal and everything it
   * covers has to be `inert` — the platform's own containment, no focus-trap dependency. Without
   * it, Shift+Tab out of the open sheet landed on a grid row BEHIND it, where `a` marks the lead
   * applied: a write the reader cannot see the target of, whose only undo is a toast. At `lg` and
   * up the pane is a column beside a list that stays fully usable, nothing is covered, and nothing
   * is inerted — Enter to look then ↓ to carry on down the queue is the whole point of that tier.
   *
   * The header and the skip link are covered too and are not in this subtree, so the sheet's state
   * is reported up to `App`. The toaster is deliberately NOT inerted: it draws above the sheet and
   * carries the only undo a mark-applied has.
   */
  const sideBySide = useMediaQuery(SIDE_BY_SIDE);
  const sheetOpen = selected !== null && !sideBySide;
  useEffect(() => {
    onSheet(sheetOpen);
    return () => {
      onSheet(false);
    };
  }, [onSheet, sheetOpen]);

  return {
    openLead,
    detail,
    setDetail,
    shownDetail,
    shownError,
    detailLoading,
    answers,
    answersError,
    retryDetail,
    leadKnown,
    focusFollowUp,
    sideBySide,
    sheetOpen,
  };
}
