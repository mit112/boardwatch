import { Fragment, useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";

import type { QueueRow } from "../../api/types";
import { applicationSite } from "../../lib/applicationSite";
import { isSafeHttpUrl } from "../../lib/format";
import { checksOf } from "../../lib/jobChecks";
import { layoutRuns, parseJobText, type JobBlock, type Run, type TextMark } from "../../lib/jobText";
import type { JobAct, JobHead, JobPanelProps, PanelAction } from "./contracts";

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

/* -------------------------------------------------------------------------------- the readings */

type Verdictish = QueueRow["verdict"] | undefined;

function verdictWords(verdict: Verdictish, none: string, unsure: string): string {
  switch (verdict) {
    case "eligible":
      return "No blocker found";
    case "uncertain":
      return unsure;
    case "ineligible":
      return "Blocker found";
    default:
      return none;
  }
}

function availabilityWords(status: QueueRow["status"] | null | undefined): string {
  switch (status) {
    case "open":
      return "Open";
    case "closed":
      return "Closed";
    case "unverifiable":
      return "Not checked";
    default:
      return "Not known";
  }
}

/** Four readings, each its own word. No tick, no green, no overall grade. */
function Readings({ row }: { row: JobHead }) {
  const items: [string, string][] = [
    ["Requirements", verdictWords(row.verdict, "Not assessed", "To check")],
    ["Second review", verdictWords(row.judge_verdict, "Not done", "Unsure")],
    ["Availability", availabilityWords(row.status)],
    ["Résumé", row.pdf_available ? "Ready" : "Not built"],
  ];
  return (
    <dl className="grid w-fit grid-cols-2 rounded-md border border-divider sm:grid-cols-[repeat(4,auto)]">
      {items.map(([label, value], index) => (
        <div key={label} className={`px-5 py-3 ${index > 0 ? "sm:border-l sm:border-divider" : ""}`}>
          <dt className="text-xs text-fg-3">{label}</dt>
          <dd className="text-sm font-medium text-fg">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/* ------------------------------------------------------------------------------------ the text */

function RunView({
  run,
  activeCheck,
  onActiveCheck,
}: {
  run: Run;
  activeCheck: number | null;
  onActiveCheck: JobPanelProps["onActiveCheck"];
}) {
  const sups = run.ends.map((id) => (
    <sup key={id} className="ml-0.5 font-sans text-xs font-semibold text-fg">
      {id}
    </sup>
  ));
  if (run.ids.length === 0) {
    return (
      <>
        {run.text}
        {sups}
      </>
    );
  }
  const active = activeCheck !== null && run.ids.includes(activeCheck);
  // Not focusable on purpose: the check beside the text is the keyboard's way in.
  return (
    <>
      <mark
        data-marks={run.ids.join(" ")}
        onMouseEnter={() => {
          onActiveCheck(run.ids[0] ?? null);
        }}
        onMouseLeave={() => {
          onActiveCheck(null);
        }}
        className={`rounded-sm bg-mark px-0.5 text-on-mark ${active ? "outline-2 outline-offset-1 outline-fg outline-solid" : ""}`}
      >
        {run.text}
      </mark>
      {sups}
    </>
  );
}

function BlockView({
  block,
  runs,
  activeCheck,
  onActiveCheck,
}: {
  block: JobBlock;
  runs: Run[];
  activeCheck: number | null;
  onActiveCheck: JobPanelProps["onActiveCheck"];
}) {
  const content = runs.map((run, i) => (
    <RunView key={i} run={run} activeCheck={activeCheck} onActiveCheck={onActiveCheck} />
  ));
  if (block.kind === "heading") return <h2 className="mt-8 text-base font-semibold first:mt-0">{content}</h2>;
  if (block.kind === "item") return <li className="mt-2">{content}</li>;
  return <p className="mt-4 first:mt-0 [h2+&]:mt-2">{content}</p>;
}

function JobText({
  body,
  marks,
  activeCheck,
  onActiveCheck,
}: {
  body: string;
  marks: TextMark[];
  activeCheck: number | null;
  onActiveCheck: JobPanelProps["onActiveCheck"];
}) {
  const blocks = useMemo(() => parseJobText(body), [body]);
  const runs = useMemo(() => layoutRuns(blocks, marks), [blocks, marks]);
  // Consecutive items make one list.
  const out: React.ReactNode[] = [];
  for (let i = 0; i < blocks.length; ) {
    const block = blocks[i] as JobBlock;
    if (block.kind !== "item") {
      out.push(
        <BlockView
          key={i}
          block={block}
          runs={runs[i] as Run[]}
          activeCheck={activeCheck}
          onActiveCheck={onActiveCheck}
        />,
      );
      i += 1;
      continue;
    }
    let j = i;
    while (j < blocks.length && blocks[j]?.kind === "item" && blocks[j]?.ordered === block.ordered) j += 1;
    const items = blocks.slice(i, j).map((item, k) => (
      <BlockView
        key={i + k}
        block={item}
        runs={runs[i + k] as Run[]}
        activeCheck={activeCheck}
        onActiveCheck={onActiveCheck}
      />
    ));
    out.push(
      block.ordered ? (
        <ol key={i} className="mt-3 list-decimal pl-6 [h2+&]:mt-1">
          {items}
        </ol>
      ) : (
        <ul key={i} className="mt-3 list-disc pl-6 [h2+&]:mt-1">
          {items}
        </ul>
      ),
    );
    i = j;
  }
  return (
    <div data-job-text className="max-w-[68ch] font-serif text-base leading-relaxed text-fg">
      {out.map((node, i) => (
        <Fragment key={i}>{node}</Fragment>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------------------------ actions */

function MoreMenu({ items }: { items: JobPanelProps["more"] }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    menu.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    const away = (event: MouseEvent): void => {
      if (event.target instanceof Node && !menu.current?.contains(event.target) && !trigger.current?.contains(event.target)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", away);
    return () => {
      document.removeEventListener("mousedown", away);
    };
  }, [open]);

  const close = (): void => {
    setOpen(false);
    trigger.current?.focus();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const all = [...(menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])];
    const at = all.indexOf(document.activeElement as HTMLElement);
    const go = (to: number): void => {
      event.preventDefault();
      all[(to + all.length) % all.length]?.focus();
    };
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "ArrowDown") go(at + 1);
    else if (event.key === "ArrowUp") go(at - 1);
    else if (event.key === "Home") go(0);
    else if (event.key === "End") go(all.length - 1);
    else if (event.key === "Tab") setOpen(false);
  };

  return (
    <div className="relative">
      <button
        ref={trigger}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => {
          setOpen((was) => !was);
        }}
        className={BUTTON}
      >
        More
      </button>
      {open ? (
        <div
          ref={menu}
          role="menu"
          aria-label="More actions"
          onKeyDown={onKeyDown}
          className="absolute right-0 bottom-full z-10 mb-2 flex w-64 flex-col rounded-md border border-frame bg-surface p-1"
        >
          {items.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              onClick={() => {
                close();
                item.onSelect();
              }}
              className="min-h-10 rounded-sm px-3 text-left text-sm text-fg hover:bg-surface-3"
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function CustomBar({ actions, more }: { actions: PanelAction[]; more: JobPanelProps["more"] }) {
  const shown = actions.slice(0, 3);
  const overflow = [
    ...actions.slice(3).map((action) => ({
      label: action.label,
      onSelect: () => {
        if (action.href !== undefined) window.open(action.href, "_blank", "noopener,noreferrer");
        else if (action.busy !== true) action.onSelect?.();
      },
    })),
    ...more,
  ];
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
          <MoreMenu items={overflow} />
        </div>
      )}
    </div>
  );
}

function ActionBar({
  row,
  recording,
  more,
  onAct,
}: Pick<JobPanelProps, "row" | "recording" | "more" | "onAct">) {
  const url = row.apply_url;
  const act = (what: JobAct) => () => {
    // While a write is unanswered the button stays focusable (focus must not fall to the page) but does nothing.
    if (!recording) onAct(what);
  };
  return (
    <div role="group" aria-label="Actions" className="flex flex-none items-center gap-3 border-t border-frame bg-surface px-6 py-3">
      {isSafeHttpUrl(url) && url !== null ? (
        <a
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          onClick={() => {
            onAct("open-form");
          }}
          onAuxClick={(event) => {
            if (event.button === 1) onAct("open-form");
          }}
          className={PRIMARY}
        >
          Open form
          <span className="sr-only"> (opens in a new tab)</span>
        </a>
      ) : (
        <button
          type="button"
          aria-disabled="true"
          title="The job board gave no application link."
          className={`${PRIMARY} opacity-60`}
        >
          Open form
        </button>
      )}
      <button
        type="button"
        aria-disabled={recording}
        onClick={act("record")}
        title="Record that you sent this application. Opening the form records nothing."
        className={BUTTON}
      >
        {recording ? "Recording…" : "Record application"}
      </button>
      <button type="button" aria-disabled={recording} onClick={act("skip")} className={BUTTON}>
        Skip
      </button>
      {more.length === 0 ? null : (
        <div className="ml-auto">
          <MoreMenu items={more} />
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
  banner,
  activeCheck,
  onActiveCheck,
  noText,
}: Pick<JobPanelProps, "detail" | "error" | "onRetry" | "banner" | "activeCheck" | "onActiveCheck" | "noText">) {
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
      {banner === null ? null : (
        <p className="mb-8 rounded-md border border-divider px-4 py-3 text-sm text-fg">{banner}</p>
      )}
      {body === null || body.trim() === "" ? (
        <p className="text-sm text-fg-2">
          {noText ?? "No text was saved for this job. Open the form to read it on the employer’s page."}
        </p>
      ) : (
        <JobText body={body} marks={marks} activeCheck={activeCheck} onActiveCheck={onActiveCheck} />
      )}
    </>
  );
}

/** The selected job: who and where, four separate readings, the employer's words with their marks, and the actions. */
export function JobPanel(props: JobPanelProps) {
  const { row, detail, error, onRetry, banner, recording, onAct, more, activeCheck, onActiveCheck, actions, readings, noText } =
    props;
  return (
    <article
      aria-label="Job"
      className="flex h-full min-h-0 flex-col overflow-hidden rounded-md border border-frame bg-surface"
    >
      <div className="min-h-0 flex-1 overflow-auto px-8 py-6 min-[2100px]:px-12 min-[2100px]:py-8">
        <Header row={row} />
        {readings === false ? (
          <div className="mt-6" />
        ) : (
          <div className="mt-6 mb-8">
            <Readings row={row} />
          </div>
        )}
        <Body
          detail={detail}
          error={error}
          onRetry={onRetry}
          banner={banner}
          activeCheck={activeCheck}
          onActiveCheck={onActiveCheck}
          {...(noText === undefined ? {} : { noText })}
        />
      </div>
      {actions === undefined ? (
        <ActionBar row={row} recording={recording} more={more} onAct={onAct} />
      ) : (
        <CustomBar actions={actions} more={more} />
      )}
    </article>
  );
}
