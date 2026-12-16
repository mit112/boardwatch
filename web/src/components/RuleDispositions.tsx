import { useState } from "react";

import type { FunnelAbstain, FunnelAbstainRule } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { BUTTON, type Col, DataTable, Explain, Lead, NOT_MEASURED, Part } from "./PanelParts";

/*
 * T301 and T302, from the funnel's own per-rule report (no new query: the run computed it once).
 *
 * T301 — which rules block the most: unmet requirement rows per rule, largest first.
 * T302 — every rule's met / unmet / ABSTAINED, in three columns that are never folded together
 * (the keystone invariant), with a rule that abstains on every row called out as a monitoring
 * failure rather than read as caution.
 *
 * Counts are requirement ROWS over the current evaluation of every open posting; one posting can
 * have several unmet rows, so these are not posting counts and the copy says so.
 */

const TOP = 15;

function pct(rate: number | null): string {
  return rate === null ? NOT_MEASURED : `${(rate * 100).toFixed(1)}%`;
}

export function flagFor(rule: FunnelAbstainRule): string | null {
  if (rule.not_applicable) return "not applicable to this profile";
  if (rule.fully_abstaining)
    return "could not decide on any row: a monitoring failure, it can never decide";
  if (rule.never_fired) return "never fired";
  return null;
}

export function topBlockers(rules: FunnelAbstainRule[]): FunnelAbstainRule[] {
  return rules
    .filter((r) => r.unmet > 0)
    .sort((a, b) => b.unmet - a.unmet || a.rule_id.localeCompare(b.rule_id))
    .slice(0, TOP);
}

const COLS: Col<FunnelAbstainRule>[] = [
  {
    head: "Rule",
    row: true,
    cell: (r) => <span title={r.rule_id}>{r.rule_id}</span>,
  },
  { head: "Met", num: true, same: (r) => r.met, cell: (r) => r.met.toLocaleString() },
  { head: "Unmet", num: true, same: (r) => r.unmet, cell: (r) => r.unmet.toLocaleString() },
  { head: "Could not decide", num: true, same: (r) => r.abstained, cell: (r) => r.abstained.toLocaleString() },
  { head: "Share undecided", num: true, same: (r) => r.abstain_rate, cell: (r) => pct(r.abstain_rate) },
  { head: "Note", same: (r) => flagFor(r), cell: (r) => flagFor(r) ?? "" },
];

export function RuleDispositions({ abstain }: { abstain: FunnelAbstain | undefined }) {
  const [all, setAll] = useState(false);
  if (abstain === undefined) {
    return (
      <Panel title="Rules">
        <Lead>This run&apos;s details predate the per-rule report.</Lead>
      </Panel>
    );
  }
  const blockers = topBlockers(abstain.rules);
  const shown = all ? blockers : blockers.slice(0, 10);
  const peak = blockers[0]?.unmet ?? 1;
  const flagged = abstain.rules.filter((r) => flagFor(r) !== null && !r.not_applicable);

  return (
    <Panel title="Rules">
      <>
        <Part title="Why jobs are not eligible" label="Blocking rules">
          <Lead>Unmet requirements per rule, most first.</Lead>
          <ol className="flex flex-col">
            {shown.map((r) => (
              <li
                key={r.rule_id}
                className="grid min-h-10 grid-cols-[minmax(0,18rem)_1fr_auto] items-center gap-x-6 border-t border-divider text-sm first:border-t-0"
              >
                <span className="truncate text-fg" title={r.rule_id}>
                  {r.rule_id}
                </span>
                <span aria-hidden="true" className="h-2 rounded-full bg-surface-3">
                  <span
                    className="block h-2 rounded-full bg-fg-3"
                    style={{ width: `${String((r.unmet / peak) * 100)}%` }}
                  />
                </span>
                <span className="tabular-nums text-fg">{r.unmet.toLocaleString()} unmet</span>
              </li>
            ))}
          </ol>
          {blockers.length <= 10 ? null : (
            <button
              type="button"
              onClick={() => {
                setAll((was) => !was);
              }}
              className={BUTTON}
            >
              {all ? "Show fewer" : `Show all ${blockers.length.toLocaleString()}`}
            </button>
          )}
        </Part>

        <Part title="Rule results" label="Abstain rate per rule">
          <Lead>
            {abstain.rule_count} rules, {abstain.fully_abstaining} could not decide on any row,{" "}
            {abstain.never_fired} never fired.
          </Lead>
          {flagged.length > 0 ? (
            <ul role="list" aria-label="Rules that cannot decide" className="text-sm text-bad">
              {flagged.map((r) => (
                <li key={r.rule_id}>
                  {r.rule_id}: {flagFor(r)}
                </li>
              ))}
            </ul>
          ) : null}
          <DataTable label="Results per rule" rows={abstain.rules} cols={COLS} rowKey={(r) => r.rule_id} />
          <Explain>
            <p>
              Counts are requirement rows over the current evaluation of every open job. A job can
              fail several rules, so these are rows, not jobs. {abstain.total_rows.toLocaleString()}{" "}
              rows in all.
            </p>
            <p>
              Met, unmet and could not decide are never folded together: a rule that cannot decide
              is a monitoring failure, not caution.
              {abstain.out_of_catalog.length > 0
                ? ` ${String(abstain.out_of_catalog_rows)} rows name rules outside the catalog: ${abstain.out_of_catalog.join(", ")}.`
                : ""}
            </p>
          </Explain>
        </Part>
      </>
    </Panel>
  );
}
