import type { QueueDetail, QueueRow } from "../../api/types";

/** The one thing that sets a row apart, or nothing. `blocker` is a confirmed unmet requirement. */
export interface RowFact {
  text: string;
  tone: "plain" | "blocker";
}

/** What the job panel reads of a job: a queue row, or a filtered-out row, which has less. */
export type JobHead = Pick<
  QueueRow,
  "posting_id" | "title" | "company" | "location" | "posted_days" | "apply_url" | "pdf_available"
> &
  Partial<Pick<QueueRow, "locations" | "verdict" | "judge_verdict" | "status">>;

/** One button of the action bar. The first three are drawn; any others go under "More". */
export interface PanelAction {
  label: string;
  title?: string;
  /** A link that opens in a new tab. Set only for a safe http(s) URL. */
  href?: string;
  onSelect?: () => void;
  /** The one main button of the screen. */
  primary?: boolean;
  /** A write for this job is unanswered: the button stays focusable and does nothing. */
  busy?: boolean;
}

export interface JobPanelProps {
  /** The selected row is always known; `detail` arrives after it. */
  row: JobHead;
  actions: PanelAction[];
  /** Said when the job has no saved text. */
  noText: string;
  detail: QueueDetail | null;
  error: string | null;
  onRetry: () => void;
  /** The check whose mark is outlined, by its number, or null. */
  activeCheck: number | null;
  onActiveCheck: (index: number | null) => void;
}

export interface ChecksPanelProps {
  row: Pick<QueueRow, "posting_id">;
  /** Replaces "Check before you apply". */
  title?: string;
  /** Leaves this check out, by its number: the screen shows it elsewhere. */
  except?: number;
  detail: QueueDetail | null;
  activeCheck: number | null;
  onActiveCheck: (index: number | null) => void;
  /** Scroll the job text to this check's mark. */
  onShowMark: (index: number) => void;
  /** "This is wrong": the reader says a reading is mistaken. Without it the button is not drawn. */
  onWrong?: () => void;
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
  /** The rule and profile field behind it, for a "Details" view. Never shown at rest. */
  rule?: string | null;
  field?: string | null;
}
