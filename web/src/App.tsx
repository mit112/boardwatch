import { useEffect, useState } from "react";

import { Icon } from "./components/Icon";
import { effectiveTheme, setTheme } from "./lib/theme";

import { FIXTURE_MODE } from "./api/client";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { PipelineHealthStrip } from "./components/PipelineHealthStrip";
import { StaleViewerBanner } from "./components/StaleViewerBanner";
import { Toaster } from "./components/Toaster";
import { useHashRoute, type Route } from "./hooks/useHashRoute";
import { useToasts } from "./hooks/useToasts";
import { useMediaQuery } from "./hooks/useMediaQuery";
import { AppliedPage } from "./routes/AppliedPage";
import { DeskPage } from "./routes/DeskPage";
import { NeedsYouPage } from "./routes/NeedsYouPage";
import { QueuePage } from "./routes/QueuePage";
import { RejectedPage } from "./routes/RejectedPage";
import { RunsPage } from "./routes/RunsPage";

/*
 * Real links, not buttons: each is the address of its view, so it can be opened in a new tab or
 * copied. `useHashRoute` reads the fragment, and `api/token.ts` reads any fragment that does not
 * start with "/" as a bearer token, so every href here starts with "#/" and never with a bare word.
 */
const TITLES: Record<Route, string> = {
  queue: "Jobs",
  applied: "Applied",
  rejected: "Filtered out",
  runs: "Runs",
  needs: "Needs you",
};

function NavLink({
  route,
  current,
  href,
  go,
}: {
  route: Route;
  current: Route;
  href: string;
  go: (route: Route) => void;
}) {
  const active = route === current;
  return (
    <a
      href={href}
      onClick={(event) => {
        // A plain click routes at once, as the buttons did (the hash event lands a turn later);
        // a modified click or a middle click is left to the browser, so "open in new tab" works.
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        go(route);
      }}
      aria-current={active ? "page" : undefined}
      className={`inline-flex min-h-8 items-center rounded-sm px-3 text-sm whitespace-nowrap focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg ${
        active
          ? "bg-surface-3 font-medium text-fg"
          : "text-fg-2 hover:bg-surface-2 hover:text-fg"
      }`}
    >
      {TITLES[route]}
    </a>
  );
}

/*
 * The theme switch: one button, pressed when the dark theme is in force. It sets an explicit
 * choice (and remembers it in this browser); until it is pressed the system preference decides.
 * The icon shows the theme you would switch TO, and the name says what it does, so neither carries
 * the state alone.
 */
function ThemeToggle() {
  const [dark, setDark] = useState(() => effectiveTheme() === "dark");
  return (
    <button
      type="button"
      aria-pressed={dark}
      aria-label="Dark theme"
      title={dark ? "Switch to the light theme" : "Switch to the dark theme"}
      onClick={() => {
        const next = dark ? "light" : "dark";
        setTheme(next);
        setDark(next === "dark");
      }}
      className="inline-flex min-h-8 min-w-8 items-center justify-center rounded-sm text-fg-2 transition-colors duration-150 ease-in-out hover:bg-surface-2 hover:text-fg"
    >
      <Icon name={dark ? "sun" : "moon"} size={18} />
    </button>
  );
}

export function App() {
  const [route, setRoute, params] = useHashRoute();
  useEffect(() => {
    document.title = `${TITLES[route]} · boardwatch`;
  }, [route]);
  // The queue link carries the remembered run and lead, as `setRoute` did: a bare `#/queue` would
  // drop the open job on the way back from Runs.
  const queueQuery = new URLSearchParams();
  if (params.run !== null) queueQuery.set("run", String(params.run));
  if (params.lead !== null) queueQuery.set("lead", String(params.lead));
  const queueHref = queueQuery.size === 0 ? "#/queue" : `#/queue?${queueQuery.toString()}`;
  /* Wide enough for the list, the job and its panels side by side; below it, the one-column page. */
  const wide = useMediaQuery("(min-width: 1400px)");
  const { toasts, push, dismiss, hold, release } = useToasts();
  /*
   * True only while the queue's detail pane is the full-screen SHEET it becomes below `lg`. The
   * sheet covers the header and the skip link, so both are inert for as long as it is up — a skip
   * link that moves focus behind an opaque modal is worse than none. The toaster is deliberately
   * not inerted: it draws above the sheet and holds the only undo a mark-applied has. `QueuePage`
   * reports the state, because the breakpoint belongs to the pane rather than here.
   */
  const [sheet, setSheet] = useState(false);

  return (
    <div className="min-h-screen bg-bg">
      {/*
        * SC 2.4.1 Bypass Blocks. Visible on focus, never otherwise.
        *
        * A BUTTON, not the usual `<a href="#view">`, and the reason is this application's URL
        * fragment: it is both the router AND the channel the CLI hands the bearer token over
        * (`api/token.ts`), where any fragment that does not begin with `/` is READ AS A TOKEN. A
        * skip link would leave `#view` in the address bar, and the next reload would send
        * `Authorization: Bearer view`. Moving focus without touching the fragment avoids that
        * outright, and it also stops the link resetting the route from Runs back to Queue.
        */}
      <button
        type="button"
        inert={sheet}
        onClick={() => {
          document.getElementById("view")?.focus();
        }}
        className="sr-only focus-visible:not-sr-only focus-visible:fixed focus-visible:top-2 focus-visible:left-2 focus-visible:z-50 focus-visible:inline-flex focus-visible:min-h-11 focus-visible:items-center focus-visible:rounded-sm focus-visible:border focus-visible:border-fg-2 focus-visible:bg-surface-2 focus-visible:px-3 focus-visible:text-sm focus-visible:text-fg"
      >
        Skip to content
      </button>
      <header inert={sheet} className="z-30 box-border min-h-12 border-b roomy:h-12 border-frame bg-surface roomy:sticky roomy:top-0">
        <div className="flex min-h-12 flex-wrap items-center gap-x-4 gap-y-1 px-4 py-1 sm:px-6 roomy:h-full roomy:min-h-0 roomy:flex-nowrap roomy:py-0">
          <span className="text-sm font-semibold text-fg">boardwatch</span>
          <nav aria-label="Views" className="flex flex-wrap items-center gap-1 roomy:flex-nowrap">
            <NavLink route="queue" current={route} href={queueHref} go={setRoute} />
            <NavLink route="applied" current={route} href="#/applied" go={setRoute} />
            <NavLink route="rejected" current={route} href="#/rejected" go={setRoute} />
            <NavLink route="runs" current={route} href="#/runs" go={setRoute} />
            {/* Kept as a tab: whether it has anything in it is not known here without a request of its own. */}
            <NavLink route="needs" current={route} href="#/needs" go={setRoute} />
          </nav>
          <span className="ml-auto flex min-w-0 items-center gap-3">
            <PipelineHealthStrip />
            {/* Dev-only by construction: `FIXTURE_MODE` is always false in a production build, so
                the `import.meta.env.DEV` literal folds this badge — and its mention of the fixture
                directory — out of the shipped bundle rather than leaving it as unreachable text. */}
            {import.meta.env.DEV && FIXTURE_MODE ? (
              <span
                className="rounded-sm bg-surface-2 px-2 py-1 text-xs text-fg-2"
                title="Serving from src/fixtures/. Add ?live=1 to talk to the API instead."
              >
                fixture data
              </span>
            ) : null}
            <ThemeToggle />
          </span>
        </div>
      </header>

      {/* Inert with the header while the sheet is up: page-level advice the sheet covers. */}
      <div inert={sheet}>
        <StaleViewerBanner />
      </div>

      <main
        id="view"
        tabIndex={-1}
        className={route === "queue" ? "" : "mx-auto max-w-[100rem] px-4 py-6 sm:px-6 sm:py-8"}
      >
        {/*
          * Wraps the route SWITCH, not the header — so a view that fails to draw leaves the nav
          * above it working, and the reader's way out is the tab they already know. `resetKeys`
          * on the route is what makes that way out real: without it, taking the tab would carry
          * this card onto the other view, which is not broken.
          */}
        <ErrorBoundary
          title="This view could not be drawn."
          hint="The links above still work, so the other view is one click away. Drawing this one again is worth a try — it reloads from the server either way, and nothing in the queue was changed by the failure."
          action="Draw this view again"
          resetKeys={[route]}
        >
          {route === "queue" ? (
            wide ? (
              <DeskPage push={push} />
            ) : (
              <QueuePage push={push} onSheet={setSheet} />
            )
          ) : route === "applied" ? (
            <AppliedPage push={push} />
          ) : route === "rejected" ? (
            <RejectedPage push={push} />
          ) : route === "needs" ? (
            <NeedsYouPage />
          ) : (
            <RunsPage />
          )}
        </ErrorBoundary>
      </main>

      <Toaster toasts={toasts} onDismiss={dismiss} onHold={hold} onRelease={release} />
    </div>
  );
}
