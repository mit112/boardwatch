import { useEffect, useState } from "react";

import { getJudgeAgreement } from "../api/client";
import type { JudgeAgreement, JudgeAgreementRun } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, Lead, Part, THEAD, plain } from "./PanelParts";
import { Sparkline } from "./RunTrends";

/*
 * T304: where the rules and the independent review read the same job differently. The review
 * promotes and a re-key demotes, so the movement is shown, not just a rate: a 3x3 matrix for the
 * newest run per list, the agreement over the last runs, and the final review's current splits
 * with links to the jobs.
 */

const VERDICTS = ["eligible", "uncertain", "ineligible", "none"] as const;
const LANE_LABEL: Record<string, string> = {
  final_gate: "Final review (can block)",
  advisory: "Advisory reading (cannot block)",
};

function Matrix({ run }: { run: JudgeAgreementRun }) {
  const cell = (d: string, j: string) =>
    run.cells.find((c) => c.deterministic === d && c.llm === j)?.count ?? 0;
  const rows = VERDICTS.filter((d) => run.cells.some((c) => c.deterministic === d));
  return (
    <div role="region" tabIndex={0} aria-label="Independent review agreement table" className="-mx-3 overflow-x-auto">
      <table className="w-full text-sm" aria-label={`Run ${String(run.run_id ?? "unknown")} agreement`}>
        <thead>
          <tr>
            <th className={`${THEAD} text-left`}>Rules \ review</th>
            {VERDICTS.slice(0, 3).map((j) => (
              <th key={j} className={`${THEAD} text-right`}>
                {plain(j)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((d) => (
            <tr key={d} className="h-10 border-t border-divider">
              <th scope="row" className="px-3 py-1 text-left font-normal text-fg">
                {d === "none" ? "No rule verdict" : plain(d)}
              </th>
              {VERDICTS.slice(0, 3).map((j) => (
                <td
                  key={j}
                  className={`px-3 py-1 text-right tabular-nums ${d === j ? "text-fg" : "text-fg-2"}`}
                >
                  {String(cell(d, j))}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

type Split = JudgeAgreement["splits"][number];

const SPLIT_COLS: Col<Split>[] = [
  {
    head: "Job",
    row: true,
    cell: (s) => (
      <span className="block max-w-[16rem] truncate min-[2100px]:max-w-[36rem]" title={`${s.title} · ${s.company}`}>
        <a className="text-fg underline decoration-divider underline-offset-4 hover:decoration-fg-2" href={`#/queue?lead=${String(s.posting_id)}`}>
          {s.title}
        </a>
        <span className="text-fg-3"> · {s.company}</span>
      </span>
    ),
  },
  { head: "Rules", cell: (s) => plain(s.deterministic) },
  { head: "Review", cell: (s) => plain(s.llm) },
];

export function JudgeAgreementPanel() {
  const [data, setData] = useState<JudgeAgreement | null>(null);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getJudgeAgreement())
      .then((d) => {
        if (live) setData(d);
      })
      .catch(() => {
        /* Diagnostic, not page-critical. */
      });
    return () => {
      live = false;
    };
  }, []);
  if (data === null || Object.keys(data.lanes).length === 0) return null;

  return (
    <Panel title="Rules and review">
      {Object.entries(data.lanes).map(([lane, runs]) => {
        const newest = runs[0];
        if (newest === undefined) return null;
        const percents = runs.map((r) => (r.total === 0 ? null : Math.round((r.agree / r.total) * 100)));
        const latest = percents[0];
        // Oldest first, so the line runs forward in time and ends on the newest night.
        const series = [...percents].reverse();
        const words = percents.map((v) => (v === null ? "Not measured" : `${String(v)}%`)).join(" · ");
        return (
          <Part key={lane} title={LANE_LABEL[lane] ?? plain(lane)}>
            <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
              <Lead>
                Run {String(newest.run_id ?? "—")}: agreed on {newest.agree.toLocaleString()} of{" "}
                {newest.total.toLocaleString()}.
              </Lead>
              <Sparkline
                values={series}
                width={200}
                description={`Agreement over the last ${String(runs.length)} runs, newest first: ${words}`}
              />
              <span className="text-sm text-fg tabular-nums">
                {latest == null ? "Not measured" : `${String(latest)}% newest`}
              </span>
              <span className="sr-only">
                Last {String(runs.length)} runs: {words}
              </span>
            </div>
            <Matrix run={newest} />
          </Part>
        );
      })}
      <Part title="Where they differ">
        <Lead>
          The final review reads {data.final_gate_splits.toLocaleString()} jobs differently from the
          rules.
        </Lead>
        <DataTable label="Latest splits" rows={data.splits} cols={SPLIT_COLS} rowKey={(s) => s.posting_id} />
        <Explain>
          <p>
            The review can promote a job and a rules re-key can demote it, so the movement is shown
            and not only a rate. The table counts the newest run of each list.
          </p>
          {data.split_rules.length > 0 ? (
            <p>
              Rules unmet on those jobs:{" "}
              {data.split_rules.map((r) => `${r.rule_id} (${String(r.count)})`).join(", ")}.
            </p>
          ) : null}
        </Explain>
      </Part>
    </Panel>
  );
}
