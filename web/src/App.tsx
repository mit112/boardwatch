import { useEffect, useState } from "react";

import { FIXTURE_MODE } from "./api/client";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { StaleViewerBanner } from "./components/StaleViewerBanner";
import { Toaster } from "./components/Toaster";
import { TITLES, TopBar } from "./components/TopBar";
import { useHashRoute } from "./hooks/useHashRoute";
import { useToasts } from "./hooks/useToasts";
import { AppliedPage } from "./routes/AppliedPage";
import { JobsPage, type JobsFacts } from "./routes/JobsPage";
import { NeedsYouPage } from "./routes/NeedsYouPage";
import { RejectedPage } from "./routes/RejectedPage";
import { RunsPage } from "./routes/RunsPage";
import { WaitingPage } from "./routes/WaitingPage";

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
  const { toasts, push, dismiss, hold, release } = useToasts();
  /* Screens that fill the window and scroll inside themselves. */
  const fills = route === "queue" || route === "applied";
  const [facts, setFacts] = useState<JobsFacts>({ today: null, pools: {}, gold: 0 });

  return (
    <div className={fills ? "flex h-dvh flex-col" : "min-h-screen"}>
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
        onClick={() => {
          document.getElementById("view")?.focus();
        }}
        className="sr-only focus-visible:not-sr-only focus-visible:fixed focus-visible:top-2 focus-visible:left-2 focus-visible:z-50 focus-visible:inline-flex focus-visible:min-h-11 focus-visible:items-center focus-visible:rounded-sm focus-visible:border focus-visible:border-fg-2 focus-visible:bg-surface-2 focus-visible:px-3 focus-visible:text-sm focus-visible:text-fg"
      >
        Skip to content
      </button>
      <header>
        <TopBar route={route} facts={facts} queueHref={queueHref} go={setRoute} openList={() => {
            window.history.pushState(null, "", "#/queue");
            // `pushState` fires no event, and every reader of the route listens for this one.
            window.dispatchEvent(new HashChangeEvent("hashchange"));
          }} />
        {/* Dev only: `FIXTURE_MODE` is always false in a production build, so this folds away. */}
        {import.meta.env.DEV && FIXTURE_MODE ? (
          <p className="px-6 text-xs text-fg-2" title="Serving from src/fixtures/. Add ?live=1 to talk to the API instead.">
            fixture data
          </p>
        ) : null}
      </header>
      <StaleViewerBanner />

      <main id="view" tabIndex={-1} className={fills ? "min-h-0 flex-1" : ""}>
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
            <JobsPage push={push} onFacts={setFacts} />
          ) : route === "applied" ? (
            <AppliedPage push={push} />
          ) : route === "rejected" ? (
            <RejectedPage push={push} />
          ) : route === "needs" ? (
            <NeedsYouPage />
          ) : route === "waiting" ? (
            <WaitingPage push={push} />
          ) : (
            <RunsPage />
          )}
        </ErrorBoundary>
      </main>

      <Toaster toasts={toasts} onDismiss={dismiss} onHold={hold} onRelease={release} />
    </div>
  );
}
