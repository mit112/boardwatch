import type { ReactNode } from "react";

import type { Answers, QueueDetail, QueueRow } from "../../api/types";

/*
 * What the parts of the Jobs screen promise each other. Every part is a controlled component: it
 * draws what it is given and reports what the reader did. Fetching, writing, undo and selection
 * live in the page.
 */

/** The job lists in the rail. "Kept apart" lists never mix with the ones above them. */
export type JobViewId = "next" | "hand" | "auto" | "due" | "senior" | "aside";

export interface JobView {
  id: JobViewId;
  label: string;
  group: "To apply" | "Kept apart";
  rows: QueueRow[];
}

/** The one thing that sets a row apart, or nothing. `blocker` is a confirmed unmet requirement. */
export interface RowFact {
  text: string;
  tone: "plain" | "blocker";
}

export interface JobGroup {
  label: string;
  count: number;
  /** Index in `rows` of the group's first job. */
  start: number;
}

export type JobAct = "open-form" | "record" | "skip" | "report";

export interface JobRailProps {
  views: JobView[];
  current: JobViewId;
  onSelect: (id: JobViewId) => void;
}

export interface JobListProps {
  /** Accessible name of the list: the current view's label. */
  label: string;
  /** Every job of the view, in order. The list pages it itself, 50 at a time. */
  rows: QueueRow[];
  groups: JobGroup[];
  factOf: (row: QueueRow) => RowFact | null;
  /** How many more places the same job is listed at; 0 for most rows. */
  foldedCount: (row: QueueRow) => number;
  selectedId: number | null;
  onSelect: (row: QueueRow) => void;
  /** Enter on a row: move focus to the job itself. */
  onEnter: (row: QueueRow) => void;
  /** A letter key on a row (`o a s r`). Never fires with a modifier or on auto-repeat. */
  onAct: (act: JobAct, row: QueueRow) => void;
  /** Search, filter and sort controls. */
  toolbar: ReactNode;
  /** One short sentence saying what this list is, when its name is not enough. */
  note?: string;
  /** Shown in place of rows when there are none. */
  empty: string;
}

export interface JobPanelProps {
  /** The selected row is always known; `detail` arrives after it. */
  row: QueueRow;
  detail: QueueDetail | null;
  error: string | null;
  onRetry: () => void;
  /** At most one sentence above the job text, or nothing. */
  banner: string | null;
  /** The write the reader asked for has not been answered yet. Never claims it landed. */
  recording: boolean;
  onAct: (act: JobAct) => void;
  /** Extra acts under "More", in order. */
  more: { label: string; onSelect: () => void }[];
  /** The check whose mark is outlined, by its number, or null. */
  activeCheck: number | null;
  onActiveCheck: (index: number | null) => void;
}

export interface ChecksPanelProps {
  row: QueueRow;
  detail: QueueDetail | null;
  activeCheck: number | null;
  onActiveCheck: (index: number | null) => void;
  /** Scroll the job text to this check's mark. */
  onShowMark: (index: number) => void;
  /** "This is wrong": the reader says a reading is mistaken. */
  onWrong: () => void;
}

export interface ApplyKitPanelProps {
  row: QueueRow;
  answers: Answers | null;
  /** Why the saved answers could not be read, in words for the reader, or null. */
  answersError: string | null;
  /** False when this server cannot open a file manager. */
  canReveal: boolean;
  onReveal: () => void;
  onCopied: (what: string) => void;
  onCopyFailed: () => void;
  /** Set once "Open form" was pressed for this job: the kit then asks whether it was sent. */
  askSent: boolean;
  recording: boolean;
  onSent: () => void;
  onNotSent: () => void;
}

/**
 * One requirement as the checks list and the job text both number it. `checksOf` in
 * `lib/jobChecks.ts` is the only place that makes these, so a mark and its check cannot disagree.
 */
export interface JobCheck {
  /** 1-based, in the order the marks appear in the text, then the checks with no mark. */
  number: number;
  state: "met" | "unmet" | "unknown";
  /** Short and plain: "1+ years of experience". Never a rule name. */
  headline: string;
  /** One sentence when the state needs explaining; null for a met requirement. */
  detail: string | null;
  /** Verbatim from the posting, or null. */
  quote: string | null;
  /** Where the quote sits in `jd_body`, or null when it has none or it is not found. */
  span: [number, number] | null;
}
