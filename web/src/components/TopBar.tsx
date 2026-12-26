import { useState, type ReactNode } from "react";

import type { Route } from "../hooks/useHashRoute";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { nice } from "../lib/jobWords";
import { POOLS, type Pool } from "../lib/session";
import { openGold, openPool } from "../lib/sessionStore";
import { readTheme, setTheme } from "../lib/theme";
import {
  APPLY_PLACES,
  SCREEN_PARTS,
  chooseApplyPlace,
  togglePart,
  useViewChoices,
} from "../lib/viewChoices";
import type { JobsFacts } from "../routes/JobsPage";
import { PipelineHealthStrip } from "./PipelineHealthStrip";

export const TITLES: Record<Route, string> = {
  queue: "Jobs",
  applied: "Applied",
  rejected: "Filtered out",
  runs: "Runs",
  needs: "Needs you",
  waiting: "Older jobs",
};

const KEPT_APART: Pool[] = ["senior", "aside", "due", "hand", "auto"];
const ELSEWHERE: Route[] = ["rejected", "needs", "runs"];

/** A menu that hangs from its button. The browser closes it on Escape and on a press outside. */
function Hanging({ id, label, current = false, children }: { id: string; label: string; current?: boolean; children: ReactNode }) {
  return (
    <>
      <button type="button" popoverTarget={id} {...(current ? { "aria-current": "page" as const } : {})}>
        {label}
      </button>
      <div id={id} popover="auto" className="hanging" aria-label={label}>
        {children}
      </div>
    </>
  );
}

function ViewMenu({ onJobs }: { onJobs: boolean }) {
  const view = useViewChoices();
  // Until a theme is chosen, the switch follows the system, as the page does.
  const system = useMediaQuery("(prefers-color-scheme: dark)") ? "dark" : "light";
  const [chosen, setChosen] = useState(readTheme);
  const theme = chosen ?? system;
  return (
    <>
      {onJobs ? (
        <>
          <h2>On screen</h2>
          <p className="note">{`For a ${view.size}-width window. The other size keeps its own choices.`}</p>
          {SCREEN_PARTS.map(({ key, label }) => (
            <button
              key={key}
              type="button"
              className="sw"
              role="switch"
              aria-checked={view.parts[view.size][key]}
              onClick={() => {
                togglePart(key);
              }}
            >
              <span>{label}</span>
            </button>
          ))}
          <h2 id="apply-opens">Apply opens the form</h2>
          <p className="note">Beside this window works when this one fills about half the screen.</p>
          <div role="radiogroup" aria-labelledby="apply-opens">
            {APPLY_PLACES.map(({ key, label }) => (
              <label key={key} className="pickone">
                <input
                  type="radio"
                  name="apply-opens"
                  checked={view.applyPlace === key}
                  onChange={() => {
                    chooseApplyPlace(key);
                  }}
                />
                {label}
              </label>
            ))}
          </div>
        </>
      ) : null}
      <h2>Look</h2>
      <button
        type="button"
        className="sw"
        role="switch"
        aria-checked={theme === "light"}
        onClick={() => {
          const next = theme === "light" ? "dark" : "light";
          setTheme(next);
          setChosen(next);
        }}
      >
        <span>Light</span>
      </button>
    </>
  );
}

export function TopBar({ route, facts, queueHref, go, openList }: {
  route: Route;
  facts: JobsFacts;
  queueHref: string;
  go: (route: Route) => void;
  /** Show a list from its first job, whatever job or run the address named. */
  openList: () => void;
}) {
  /*
   * Real links, so each can be opened in a new tab or copied. Every href starts with "#/": the token
   * reader takes any other fragment for a bearer token.
   */
  const link = (to: Route, href: string, children: ReactNode = TITLES[to], before?: () => void) => (
    <a
      key={href + String(before !== undefined)}
      href={href}
      aria-current={before === undefined && route === to ? "page" : undefined}
      onClick={(event) => {
        // A plain press routes at once; "open in a new tab" is left to the browser.
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover?.();
        if (before === undefined) go(to);
        else {
          before();
          openList();
        }
      }}
    >
      {children}
    </a>
  );
  return (
    <div className="top">
      <b>boardwatch</b>
      <nav aria-label="Views">
        {link("queue", queueHref)}
        {link("applied", "#/applied")}
        {facts.gold === 0 ? null : (
          <span className="gold">{link("queue", "#/queue", <>Gold <i>{nice(facts.gold)}</i></>, openGold)}</span>
        )}
      </nav>
      <div className="end">
        <PipelineHealthStrip />
        {facts.today === null || facts.today === 0 ? null : <span className="count">{`${nice(facts.today)} applied today`}</span>}
        <Hanging id="view-menu" label="View">
          <ViewMenu onJobs={route === "queue"} />
        </Hanging>
        <Hanging id="more-menu" label="More" current={route === "waiting" || ELSEWHERE.includes(route)}>
          <h2>Kept apart</h2>
          {KEPT_APART.map((pool) => {
            const count = facts.pools[pool];
            return (
              <span key={pool}>
                {link(
                  "queue",
                  "#/queue",
                  <>
                    <span>{POOLS[pool].label}</span>
                    {count === undefined ? null : <i>{nice(count)}</i>}
                  </>,
                  () => {
                    openPool(pool);
                  },
                )}
              </span>
            );
          })}
          {link("waiting", "#/waiting")}
          <h2>Elsewhere</h2>
          {ELSEWHERE.map((to) => link(to, `#/${to}`))}
        </Hanging>
      </div>
    </div>
  );
}
