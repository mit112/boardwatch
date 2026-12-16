import { useMemo, useState } from "react";

import { checkCountLine, checksForList, checksOf, uncheckedSkills } from "../../lib/jobChecks";
import type { ChecksPanelProps, JobCheck } from "./contracts";

export const STATE_WORD: Record<JobCheck["state"], string> = {
  met: "Met",
  unmet: "Not met",
  unknown: "Not known",
};
// Colour only ever backs the word: green for one requirement confirmed met, red for a confirmed blocker.
export const STATE_TONE: Record<JobCheck["state"], string> = {
  met: "text-ok",
  unmet: "text-bad",
  unknown: "text-fg-3",
};

const TEXT_BUTTON =
  "inline-flex min-h-6 items-center rounded-sm text-sm text-fg-2 underline underline-offset-4 hover:text-fg";

function Check({
  check,
  open,
  active,
  onToggle,
  onActiveCheck,
  onShowMark,
  onWrong,
}: {
  check: JobCheck;
  open: boolean;
  active: boolean;
  onToggle: () => void;
  onActiveCheck: ChecksPanelProps["onActiveCheck"];
  onShowMark: ChecksPanelProps["onShowMark"];
  onWrong: ChecksPanelProps["onWrong"];
}) {
  const bodyId = `check-${String(check.number)}-body`;
  return (
    <li
      data-check={check.number}
      className={`border-t border-divider first:border-t-0 ${active ? "bg-surface-2 outline-2 -outline-offset-2 outline-fg outline-solid" : ""}`}
      onMouseEnter={() => {
        onActiveCheck(check.number);
      }}
      onMouseLeave={() => {
        onActiveCheck(null);
      }}
      onFocus={() => {
        onActiveCheck(check.number);
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) onActiveCheck(null);
      }}
    >
      <div className="grid grid-cols-[24px_1fr_auto] items-start gap-x-3 gap-y-1 px-6 py-3">
        <span
          aria-hidden="true"
          className="grid size-6 place-items-center rounded-sm border border-control text-xs font-semibold text-fg tabular-nums"
        >
          {check.number}
        </span>
        <button
          type="button"
          aria-expanded={open}
          aria-controls={bodyId}
          aria-label={`Check ${String(check.number)}: ${check.headline}`}
          onClick={onToggle}
          className="min-h-6 rounded-sm text-left text-sm font-medium text-fg"
        >
          {check.headline}
        </button>
        <span className={`text-sm ${STATE_TONE[check.state]}`}>{STATE_WORD[check.state]}</span>
        {open ? (
          <div id={bodyId} className="col-span-2 col-start-2 flex flex-col gap-2">
            {check.detail === null ? null : <p className="text-sm text-fg-2">{check.detail}</p>}
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
              {check.span === null ? null : (
                <button
                  type="button"
                  onClick={() => {
                    onShowMark(check.number);
                  }}
                  className={TEXT_BUTTON}
                >
                  Show in text
                </button>
              )}
              {onWrong === undefined ? null : (
                <button type="button" onClick={onWrong} className={TEXT_BUTTON}>
                  This is wrong
                </button>
              )}
            </div>
          </div>
        ) : null}
      </div>
    </li>
  );
}

function Inner({ row, title, except, detail, activeCheck, onActiveCheck, onShowMark, onWrong }: ChecksPanelProps) {
  const checks = useMemo(
    () => (detail === null ? [] : checksOf(detail).filter((check) => check.number !== except)),
    [detail, except],
  );
  const listed = useMemo(() => checksForList(checks), [checks]);
  const skills = useMemo(
    () => (detail === null ? { count: 0, names: [] } : uncheckedSkills(detail)),
    [detail],
  );
  // The reader's own opens and closes. Until they touch one, the first open question is open.
  const [toggled, setToggled] = useState<Record<number, boolean>>({});
  const [skillsOpen, setSkillsOpen] = useState(false);
  const firstOpen = listed.find((check) => check.state !== "met")?.number ?? null;

  return (
    <section
      aria-labelledby="checks-title"
      data-job={row.posting_id}
      className="flex min-h-0 flex-col rounded-md border border-frame bg-surface"
    >
      <div className="flex min-h-14 items-center gap-3 border-b border-frame px-6 py-3">
        <h2 id="checks-title" className="text-sm font-semibold text-fg">
          {title ?? "Check before you apply"}
        </h2>
        <span className="ml-auto text-sm text-fg-3">
          {detail === null ? "" : checkCountLine(checks)}
        </span>
      </div>
      {detail === null ? (
        <p role="status" className="px-6 py-4 text-sm text-fg-2">
          Loading
        </p>
      ) : listed.length === 0 ? (
        <p className="px-6 py-4 text-sm text-fg-2">No requirements were read from this job.</p>
      ) : (
        <ul className="min-h-0 overflow-auto">
          {listed.map((check) => (
            <Check
              key={check.number}
              check={check}
              open={toggled[check.number] ?? check.number === firstOpen}
              active={activeCheck === check.number}
              onToggle={() => {
                setToggled((prev) => ({
                  ...prev,
                  [check.number]: !(prev[check.number] ?? check.number === firstOpen),
                }));
              }}
              onActiveCheck={onActiveCheck}
              onShowMark={onShowMark}
              onWrong={onWrong}
            />
          ))}
        </ul>
      )}
      {skills.count === 0 ? null : (
        <div className="border-t border-divider">
          <button
            type="button"
            aria-expanded={skillsOpen}
            onClick={() => {
              setSkillsOpen((open) => !open);
            }}
            className="flex min-h-10 w-full items-center justify-between gap-3 px-6 py-2 text-left text-sm text-fg-2"
          >
            <span>{`${String(skills.count)} ${skills.count === 1 ? "skill" : "skills"} named in the job, not checked`}</span>
            <span className="text-fg-3">{skillsOpen ? "Hide" : "Show"}</span>
          </button>
          {skillsOpen ? (
            <p className="px-6 pb-3 text-sm text-fg-2">{skills.names.join(", ")}</p>
          ) : null}
        </div>
      )}
    </section>
  );
}

/** "Check before you apply": the requirements the rules read, unmet first, then unknown, then met. */
export function ChecksPanel(props: ChecksPanelProps) {
  // A new job starts with its own first open question open, never the previous job's opens.
  return <Inner key={props.row.posting_id} {...props} />;
}
