import { Fragment, useMemo } from "react";

import { layoutRuns, parseJobText, type JobBlock, type Run, type TextMark } from "../lib/jobText";

type OnActiveCheck = (index: number | null) => void;

function RunView({
  run,
  activeCheck,
  onActiveCheck,
}: {
  run: Run;
  activeCheck: number | null;
  onActiveCheck: OnActiveCheck;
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
  onActiveCheck: OnActiveCheck;
}) {
  const content = runs.map((run, i) => (
    <RunView key={i} run={run} activeCheck={activeCheck} onActiveCheck={onActiveCheck} />
  ));
  if (block.kind === "heading") return <h2 className="mt-8 text-base font-semibold first:mt-0">{content}</h2>;
  if (block.kind === "item") return <li className="mt-2">{content}</li>;
  return <p className="mt-4 first:mt-0 [h2+&]:mt-2">{content}</p>;
}

export function JobText({
  body,
  marks,
  activeCheck,
  onActiveCheck,
}: {
  body: string;
  marks: TextMark[];
  activeCheck: number | null;
  onActiveCheck: OnActiveCheck;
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
    <div data-job-text className="max-w-[72ch] text-base leading-relaxed text-fg">
      {out.map((node, i) => (
        <Fragment key={i}>{node}</Fragment>
      ))}
    </div>
  );
}
