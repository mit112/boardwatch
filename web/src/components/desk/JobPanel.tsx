import { useMemo } from "react";

import { applicationSite } from "../../lib/applicationSite";
import { checksOf } from "../../lib/jobChecks";
import type { TextMark } from "../../lib/jobText";
import { JobText } from "../JobText";
import { MoreMenu } from "../MoreMenu";
import type { JobHead, JobPanelProps, PanelAction } from "./contracts";

const BUTTON =
  "inline-flex h-10 items-center justify-center rounded-sm border border-control px-4 text-sm font-medium text-fg hover:bg-surface-2 aria-disabled:text-fg-3";
const PRIMARY =
  "inline-flex h-10 items-center justify-center rounded-sm bg-primary px-6 text-sm font-semibold text-on-primary";

/* ------------------------------------------------------------------------------------ header */

function postedWords(days: number | null | undefined): string | null {
  if (days == null) return null;
  if (days === 0) return "posted today";
  if (days === 1) return "posted yesterday";
  return `posted ${String(days)} days ago`;
}

function placeWords(row: JobHead): string {
  const places = row.locations ?? [];
  if (places.length > 1) return `${places[0] ?? ""} and ${String(places.length - 1)} more`;
  return places[0] ?? row.location ?? "Place not listed";
}

function Header({ row }: { row: JobHead }) {
  const site = applicationSite(row.apply_url);
  const line = [
    row.company,
    placeWords(row),
    postedWords(row.posted_days),
    site === null ? null : `Apply on ${site}`,
  ].filter((part): part is string => part !== null && part !== "");
  return (
    <header>
      <h1 className="max-w-[44ch] text-lg leading-snug font-semibold text-fg text-balance">
        {row.title}
      </h1>
      <p className="mt-1 text-sm text-fg-2">{line.join(" · ")}</p>
    </header>
  );
}

/* ------------------------------------------------------------------------------------ actions */

function ActionBar({ actions }: { actions: PanelAction[] }) {
  const shown = actions.slice(0, 3);
  const overflow = actions.slice(3).map((action) => ({
    label: action.label,
    onSelect: () => {
      if (action.href !== undefined) window.open(action.href, "_blank", "noopener,noreferrer");
      else if (action.busy !== true) action.onSelect?.();
    },
  }));
  return (
    <div role="group" aria-label="Actions" className="flex flex-none items-center gap-3 border-t border-frame bg-surface px-6 py-3">
      {/* Keyed by place: a label that changes ("This is wrong", then "Withdraw flag") must not make a
          new button, which would drop the focus that is on it. */}
      {shown.map((action, place) => {
        const style = action.primary === true ? PRIMARY : BUTTON;
        return action.href !== undefined ? (
          <a
            key={place}
            href={action.href}
            target="_blank"
            rel="noopener noreferrer"
            {...(action.title === undefined ? {} : { title: action.title })}
            className={style}
          >
            {action.label}
            <span className="sr-only"> (opens in a new tab)</span>
          </a>
        ) : (
          <button
            key={place}
            type="button"
            aria-disabled={action.busy === true}
            {...(action.title === undefined ? {} : { title: action.title })}
            onClick={() => {
              if (action.busy !== true) action.onSelect?.();
            }}
            className={style}
          >
            {action.label}
          </button>
        );
      })}
      {overflow.length === 0 ? null : (
        <div className="ml-auto">
          <MoreMenu items={overflow} className={BUTTON} />
        </div>
      )}
    </div>
  );
}

/* -------------------------------------------------------------------------------------- panel */

function Body({
  detail,
  error,
  onRetry,
  activeCheck,
  onActiveCheck,
  noText,
}: Pick<JobPanelProps, "detail" | "error" | "onRetry" | "activeCheck" | "onActiveCheck" | "noText">) {
  const marks = useMemo<TextMark[]>(
    () =>
      detail === null
        ? []
        : checksOf(detail).flatMap((check) =>
            check.span === null ? [] : [{ id: check.number, span: check.span }],
          ),
    [detail],
  );
  if (detail === null) {
    return error === null ? (
      <p role="status" className="text-sm text-fg-2">
        Loading the job
      </p>
    ) : (
      <div role="alert" className="flex flex-col items-start gap-3">
        <p className="text-sm text-fg">{error}</p>
        <button type="button" onClick={onRetry} className={BUTTON}>
          Try again
        </button>
      </div>
    );
  }
  const body: string | null = detail.jd_body;
  return (
    <>
      {body === null || body.trim() === "" ? (
        <p className="text-sm text-fg-2">
          {noText}
        </p>
      ) : (
        <JobText body={body} marks={marks} activeCheck={activeCheck} onActiveCheck={onActiveCheck} />
      )}
    </>
  );
}

/** The selected job: who and where, the employer's words with their marks, and the actions. */
export function JobPanel({ row, detail, error, onRetry, activeCheck, onActiveCheck, actions, noText }: JobPanelProps) {
  return (
    <article
      aria-label="Job"
      className="flex h-full min-h-0 flex-col overflow-hidden rounded-md border border-frame bg-surface"
    >
      <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-auto px-8 py-6 min-[2100px]:px-12 min-[2100px]:py-8">
        <Header row={row} />
        <div>
          <Body
            detail={detail}
            error={error}
            onRetry={onRetry}
            activeCheck={activeCheck}
            onActiveCheck={onActiveCheck}
            noText={noText}
          />
        </div>
      </div>
      <ActionBar actions={actions} />
    </article>
  );
}
