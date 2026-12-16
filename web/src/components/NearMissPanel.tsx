import { useEffect, useState } from "react";

import { getNearMisses } from "../api/client";
import type { NearMissRule, NearMissesResponse } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { BUTTON, Explain, Lead } from "./PanelParts";

/*
 * T303: the near-miss list. Open jobs blocked by exactly one unmet requirement, grouped by that
 * requirement — where a ruling or a profile fact turns into applications. Read only: a ruling still
 * goes through policy.
 *
 * The cohort is narrowed to jobs that pass the pipeline's title and location gates, so the
 * number is "real jobs but for one requirement", not every posting with one unmet row. A posting
 * with that one unmet row AND an abstain on a blocking rule is counted apart and never added to the
 * near-miss count: an abstain is not a pass.
 *
 * This is the store as it stands now, not the run selected above.
 */

const CLAUSE_LABEL: Record<string, string> = {
  excluded_title: "an excluded title",
  remote_only: "not remote",
  non_us_location: "outside the target countries",
  foreign_ad_marker: "a foreign job ad",
  out_of_field: "outside the role taxonomy",
};

function RuleRow({ rule, peak }: { rule: NearMissRule; peak: number }) {
  const hasMore = rule.requirements.length > 0 || rule.with_abstain > 0 || rule.samples.length > 0;
  return (
    <li className="flex flex-col border-t border-divider first:border-t-0">
      <div className="grid min-h-10 grid-cols-[minmax(0,18rem)_1fr_auto] items-center gap-x-6 text-sm">
        <span className="truncate text-fg" title={rule.rule_id}>
          {rule.rule_id}
        </span>
        <span aria-hidden="true" className="h-2 rounded-full bg-surface-3">
          <span
            className="block h-2 rounded-full bg-fg-3"
            style={{ width: `${String((rule.count / peak) * 100)}%` }}
          />
        </span>
        <span className="tabular-nums text-fg">{rule.count.toLocaleString()} near-misses</span>
      </div>
      {hasMore ? (
        <details>
          <summary className="flex min-h-8 w-fit cursor-pointer items-center rounded-sm text-xs text-fg-3 hover:text-fg-2">
            Details
          </summary>
          <div className="flex flex-col gap-2 pb-3">
            {rule.requirements.length > 0 ? (
              <p className="text-xs text-fg-3">
                Asked: {rule.requirements.map((r) => `${r.text} (${r.count.toLocaleString()})`).join(" · ")}
              </p>
            ) : null}
            {rule.with_abstain > 0 ? (
              <p className="text-xs text-fg-3">
                {rule.with_abstain.toLocaleString()} more have this one unmet requirement and an
                undecided blocking rule. Not counted above.
              </p>
            ) : null}
            {rule.samples.length > 0 ? (
              <ul className="flex flex-col gap-2">
                {rule.samples.map((s) => (
                  <li key={s.posting_id} className="text-sm">
                    <span className="text-fg">{s.title}</span> <span className="text-fg-2">· {s.company}</span>
                    <blockquote className="mt-1 border-l border-divider pl-3 text-xs break-words text-fg-2">
                      {s.quote}
                    </blockquote>
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        </details>
      ) : null}
    </li>
  );
}

export function NearMissPanel() {
  const [data, setData] = useState<NearMissesResponse | null>(null);
  const [all, setAll] = useState(false);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getNearMisses())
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
  if (data === null) return null;
  if (!data.available)
    return (
      <Panel title="Near misses">
        <Lead>Near-misses are computed at the end of each nightly run; none has run yet.</Lead>
      </Panel>
    );
  if (!data.profile) return null;

  const gatedOut = data.gated_out.reduce((sum, g) => sum + g.count, 0);
  const peak = data.rules[0]?.count || 1;
  const rules = all ? data.rules : data.rules.slice(0, 10);

  return (
    <Panel title="Near misses" end={<span className="text-sm text-fg-3">As of run {data.run_id}</span>}>
      <Lead>
        {data.near_misses.toLocaleString()} open jobs are blocked by exactly one unmet requirement.
      </Lead>
      {data.rules.length > 0 ? (
        <ol aria-label="Near-misses by rule" className="flex flex-col">
          {rules.map((rule) => (
            <RuleRow key={rule.rule_id} rule={rule} peak={peak} />
          ))}
        </ol>
      ) : null}
      {data.rules.length <= 10 ? null : (
        <button
          type="button"
          onClick={() => {
            setAll((was) => !was);
          }}
          className={BUTTON}
        >
          {all ? "Show fewer" : `Show all ${data.rules.length.toLocaleString()}`}
        </button>
      )}
      <Explain>
        <p>
          Only open jobs that pass the title and location checks, with nothing undecided, are
          counted. Of {data.blocked.toLocaleString()} blocked jobs, {data.one_unmet.toLocaleString()}{" "}
          hold exactly one blocking unmet requirement.
          {gatedOut > 0
            ? ` The checks left out ${gatedOut.toLocaleString()}: ${data.gated_out
                .map((g) => `${g.count.toLocaleString()} ${CLAUSE_LABEL[g.clause] ?? g.clause}`)
                .join(", ")}.`
            : ""}
          {data.with_abstain > 0
            ? ` ${data.with_abstain.toLocaleString()} more also have an undecided blocking rule and are not counted.`
            : ""}
        </p>
        <p>This is the store as it stands now, not the run selected.</p>
      </Explain>
    </Panel>
  );
}
