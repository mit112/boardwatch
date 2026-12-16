import { useCallback, useEffect, useState } from "react";

import type { QueueRow } from "../api/types";
import { openApplyUrl } from "../components/ApplyLink";
import { ApplyReturnPrompt } from "../components/ApplyReturnPrompt";
import { DetailPane, PANE_ID } from "../components/DetailPane";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { Icon } from "../components/Icon";
import { QueueTable } from "../components/QueueTable";
import { LensTabs, QueueSummary } from "../components/QueueSummary";
import { FILTER_INPUT_ID, QueueToolbar } from "../components/QueueToolbar";
import { RecordedPanel, SessionBar, SessionDone } from "../components/ApplySession";
import { SavedViews } from "../components/SavedViews";
import { StatusBand } from "../components/StatusBand";
import { useApplySession } from "../hooks/useApplySession";
import { useHashRoute } from "../hooks/useHashRoute";
import { usePaneDetail, focusRow } from "../hooks/usePaneDetail";
import { useQueueData } from "../hooks/useQueueData";
import { useQueueFilters } from "../hooks/useQueueFilters";
import { useRecordActions } from "../hooks/useRecordActions";
import type { ToastRequest } from "../hooks/useToasts";
import { REVIEW_REASON_LABELS, reviewLaneSentence } from "../lib/reviewReasons";
import { relatedPostings } from "../lib/similar";

export { NO_MODE } from "../hooks/useQueueFilters";

const SECTION_CLEAR = "No check held these back";
const SECTION_MOVED = "Moved here by you";


/*
 * One review reason, as a toggle. Pressed is a filled chip with the word "pressed" carried by
 * `aria-pressed` and by the fill — never colour alone (SC 1.4.1) — and the `aria-label` starts
 * with the visible label and count so Label in Name holds (SC 2.5.3) before it names the action
 * `aria-pressed` cannot convey.
 */
function ReasonChip({
  label,
  count,
  active,
  onToggle,
}: {
  label: string;
  count: number;
  active: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      aria-label={`${label} ${count.toLocaleString()} — ${active ? "showing only these, activate to clear" : "show only these"}`}
      onClick={onToggle}
      className={`inline-flex min-h-11 cursor-pointer items-center gap-2 rounded-sm px-3 text-sm transition-colors duration-[120ms] ease-snap ${
        active
          ? "bg-primary font-medium text-on-primary"
          : "bg-surface text-fg-2 shadow-card hover:bg-surface-2 hover:text-fg"
      }`}
    >
      <span>{label}</span>
      <span className={`tabular-nums ${active ? "text-on-primary" : "text-fg-3"}`}>
        {count.toLocaleString()}
      </span>
    </button>
  );
}


export function QueuePage({
  push,
  onSheet,
}: {
  push: (request: ToastRequest) => void;
  onSheet: (open: boolean) => void;
}) {
  /*
   * The open lead and the run filter live in the URL (`#/queue?run=5&lead=61310`), not in state:
   * they are the two things a reader points AT rather than does, so they have to be sendable,
   * bookmarkable and reloadable. `useHashRoute` is called here rather than passed down from `App`
   * because it subscribes to `hashchange` itself and the route above needs neither key.
   */
  const [, , routeParams, setRouteParams] = useHashRoute();
  const selected = routeParams.lead;
  const runFilter = routeParams.run;
  const {
    data,
    loadError,
    setLoadError,
    removed,
    stashed,
    newCount,
    newIds,
    tokenNonce,
    setTokenNonce,
    adopt,
    ...queue
  } = useQueueData();
  /*
   * The keyboard CURSOR, which is not the selection: ↓/↑ walk the list without opening a pane and
   * without fetching a detail per row, and Enter opens the one you stopped on. One cursor for both
   * tables, because a posting id is unique across them and arrow keys never leave the table that
   * has focus anyway.
   */
  const [activeId, setActiveId] = useState<number | null>(null);
  const { openLead, setDetail, shownDetail, shownError, detailLoading, answers, focusFollowUp, sideBySide, sheetOpen } =
    usePaneDetail({ data, selected, setRouteParams, onSheet });
  const filters = useQueueFilters({ data, removed, newIds, runFilter, setRouteParams });
  const {
    routing, availableLenses, lens, setLens, reviewOnly, query, setQuery, location, setLocation,
    minScore, setMinScore, board, setBoard, mode, setMode, applyFirst, setApplyFirst, hideThin,
    setHideThin, hideUnverifiable, setHideUnverifiable, hideSimilar, setHideSimilar, facet,
    reasonFacet, sort, setSort, toggleReason, toggleFacet, currentView, applyView, moreActive,
    activeFilters, resetFilters, emptyHint, sortedApply, sortedReview, similarApply,
    similarReview, visible, visibleReview, visibleManual, reviewFilterOn, navList, lensCounts,
    boardCounts, modeCounts, reasonCounts, bandCounts, lensLabel, laneTotal, newTotal, followUpsDue,
  } = filters;
  const applySession = useApplySession({ selected, navList, tokenNonce, openLead, setActiveId });
  const {
    applied, retryApplied, recordedState, session, setSession, sessionEnd, recordedPanel,
    setRecordedPanel, returnPrompt, setReturnPrompt, noteApplyOpened, openAndFocus, startSession,
    endSession,
  } = applySession;
  const { collapsing, act, followUp, moveSelected, selection, clearSelection, markedRows, manualIds, companyRows, selectCompany } =
    useRecordActions({
      push, selected, openLead, setDetail, setActiveId, navList, visible, visibleManual,
      reviewFilterOn, queue: { data, ...queue }, session: applySession,
    });

  /*
   * The one shortcut that is safe on `window`: it only moves focus. Everything that WRITES is
   * handled on the grid, where a row must already be focused, so no keystroke aimed at the filter
   * box can mark a lead applied. Guarded against firing while the reader is typing.
   */
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      const tag = target?.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
      const input = document.getElementById(FILTER_INPUT_ID);
      if (input === null) return;
      event.preventDefault();
      input.focus();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  const openApply = useCallback(
    (row: QueueRow) => {
      if (!openApplyUrl(row.apply_url)) {
        push({ message: `No usable apply link for ${row.company} — ${row.title}.`, tone: "error" });
        return;
      }
      noteApplyOpened(row);
    },
    [push, noteApplyOpened],
  );

  /* The neighbours IN THE VISIBLE ORDER, for the workspace's previous and next buttons. */
  const navIndex = selected === null ? -1 : navList.findIndex((row) => row.posting_id === selected);
  const previousRow = navIndex > 0 ? navList[navIndex - 1] : undefined;
  const nextRow = navIndex !== -1 ? navList[navIndex + 1] : undefined;
  const goTo = useCallback(
    (row: QueueRow) => {
      setActiveId(row.posting_id);
      openLead(row.posting_id);
    },
    [openLead],
  );

  if (loadError !== null) {
    /*
     * `role="alert"`, and a line that says what to DO, with the way to do it on the page: this
     * state renders as the whole page, and a status code on its own is not an error a reader can
     * act on. The technical text is kept, under the plain sentence, for whoever has to report it.
     */
    return (
      <div role="alert" className="max-w-2xl rounded-md bg-surface-2 p-5">
        <h2 className="text-base text-fg">The jobs could not be loaded.</h2>
        <p className="mt-1 text-sm text-fg-2">
          The page reads the store the command line maintains. Trying again usually works; if it
          keeps failing, re-open the URL <code className="font-mono text-fg-3">boardwatch web</code>{" "}
          printed — that URL carries the session token.
        </p>
        <p className="mt-2 text-xs text-fg-3">{loadError}</p>
        <button
          type="button"
          onClick={() => {
            setLoadError(null);
            setTokenNonce((current) => current + 1);
          }}
          className="mt-4 inline-flex min-h-11 items-center gap-2 rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary transition-colors duration-150 ease-in-out hover:bg-primary-strong"
        >
          <Icon name="refresh" />
          Try again
        </button>
      </div>
    );
  }

  if (data === null) {
    /* The layout of the page, empty: the summary, the lists and the workspace hold their places so
       nothing jumps when the jobs arrive, and the sentence says what is happening. */
    return (
      <div className="mx-auto flex w-full max-w-[100rem] flex-col gap-5" aria-busy="true">
        <p role="status" className="text-sm text-fg-2">
          Loading your jobs…
        </p>
        <span className="skeleton h-24 w-full" />
        <span className="skeleton h-11 w-2/3" />
        <div className="grid gap-4 lg:grid-cols-[minmax(22rem,30rem)_minmax(0,1fr)]">
          <div className="flex flex-col gap-2">
            {[0, 1, 2, 3, 4, 5].map((index) => (
              <span key={index} className="skeleton h-24 w-full" />
            ))}
          </div>
          <span className="skeleton hidden h-96 w-full lg:block" />
        </div>
      </div>
    );
  }

  const manualRows = data.manual ?? [];
  const showExplore = !reviewFilterOn && visible.length > 0;
  const showReview = visibleReview.length > 0;
  const showManual = !reviewFilterOn && visibleManual.length > 0;
  const bothEmpty =
    data.rows.length === 0 && data.review.length === 0 && manualRows.length === 0;

  const apply = (row: QueueRow) => {
    act(row, "applied");
  };

  const table = (kind: "explore" | "review" | "manual") => {
    const rows = kind === "explore" ? visible : kind === "review" ? visibleReview : visibleManual;
    return (
      <QueueTable
        label={
          kind === "explore" ? SECTION_CLEAR : kind === "review" ? "Needs review" : SECTION_MOVED
        }
        rows={rows}
        /* The bulk selection is the apply list's — and Apply by hand's, so a block can be moved
           back in one write. A review job is held for a look, so "skip the whole block" is not
           what that list is for. */
        {...(kind === "explore" ? { selection, onSelectCompany: selectCompany } : {})}
        {...(kind === "manual" ? { selection } : {})}
        similarOf={(row) =>
          kind === "explore"
            ? similarApply.get(row.posting_id)
            : kind === "review"
              ? similarReview.get(row.posting_id)
              : undefined
        }
        emptyHint={emptyHint}
        selectedId={selected}
        activeId={activeId}
        onActivate={setActiveId}
        collapsing={collapsing}
        onOpenApply={openApply}
        onSelect={(row) => {
          // Re-clicking the open row must not rewrite the hash: the detail effect is keyed on
          // `selected`, and a no-op write that still produced a new value would re-fire it and
          // drop the workspace back to its loading state.
          if (row.posting_id === selected) return;
          openLead(row.posting_id);
        }}
        onApplied={apply}
        onSkip={(row) => {
          act(row, "skipped");
        }}
        onReport={(row) => {
          act(row, "reported");
        }}
        onFollowUp={focusFollowUp}
      />
    );
  };

  const closeWorkspace = () => {
    /* Escape, the back button and the ✕ all land here, and all have to leave the cursor somewhere
       a keyboard reader can carry on from — see `focusRow`. */
    const opener = selected;
    setRecordedPanel(null);
    openLead(null);
    if (opener !== null) focusRow(opener);
  };

  return (
    <div className="mx-auto flex w-full max-w-[100rem] flex-col gap-5">
      {/* Grouped so the summary, the lists' controls and the refresh line take ONE `inert` while
          the narrow sheet covers them. */}
      <div className="flex flex-col gap-4" inert={sheetOpen}>
        <header>
          <h1 className="page-title">Jobs</h1>
          <p className="mt-1 text-sm text-fg-2">Find a job to review, open its application, and record it when you’ve applied.</p>
        </header>

        {session === null ? null : (
          <SessionBar
            count={session.count}
            batch={session.batch}
            onSetBatch={(batch) => {
              setSession({ ...session, batch });
            }}
            onEnd={endSession}
          />
        )}

        <LensTabs lens={lens} onLens={setLens} counts={lensCounts} available={availableLenses} />
        {routing?.problem == null ? null : (
          <p role="alert" className="max-w-[72ch] text-sm text-fg-2">
            Some jobs may be in the wrong list, because a routing file could not be read:{" "}
            {routing.problem}
          </p>
        )}

        <QueueToolbar
          query={query}
          onQuery={setQuery}
          location={location}
          onLocation={setLocation}
          mode={mode}
          onMode={setMode}
          modes={modeCounts}
          applyFirst={applyFirst !== ""}
          onApplyFirst={(on) => {
            setApplyFirst(on ? "1" : "");
          }}
          sort={sort}
          onSort={setSort}
          board={board}
          onBoard={setBoard}
          boards={boardCounts}
          minScore={minScore}
          onMinScore={setMinScore}
          hideThin={hideThin !== ""}
          onHideThin={(on) => {
            setHideThin(on ? "1" : "");
          }}
          hideUnverifiable={hideUnverifiable !== ""}
          onHideUnverifiable={(on) => {
            setHideUnverifiable(on ? "1" : "");
          }}
          hideSimilar={hideSimilar !== ""}
          onHideSimilar={(on) => {
            setHideSimilar(on ? "1" : "");
          }}
          views={
            <SavedViews
              current={currentView}
              onApply={applyView}
              onError={(message) => {
                push({ message, tone: "error" });
              }}
            />
          }
          moreActive={moreActive}
          activeFilters={activeFilters}
          onReset={resetFilters}
          selectedCount={markedRows.length}
          onSkipSelected={() => {
            moveSelected("skip");
          }}
          onManualSelected={() => {
            moveSelected("manual");
          }}
          onUnmanualSelected={() => {
            moveSelected("unmanual");
          }}
          bulkFromManual={
            markedRows.length > 0 && markedRows.every((row) => manualIds.has(row.posting_id))
          }
          onClearSelection={clearSelection}
        />

        <QueueSummary
          newCount={newTotal}
          newActive={facet === "new"}
          onToggleNew={() => {
            toggleFacet("new");
          }}
          recorded={recordedState}
          onRetryRecorded={retryApplied}
          followUpsDue={followUpsDue}
          followUpsActive={facet === "follow_up_due"}
          onToggleFollowUps={() => {
            toggleFacet("follow_up_due");
          }}
          quietApplications={
            applied.kind === "ready" ? (applied.data.counts.quiet ?? 0) : null
          }
          quietHref="#/applied"
          onStart={startSession}
          startLabel={session === null ? "Start applying" : "Continue applying"}
          canStart={navList.length > 0}
          scoped={
            activeFilters.length -
              (facet === null ? 0 : 1) -
              (reasonFacet === null ? 0 : 1) -
              (reviewOnly ? 1 : 0) >
            0
          }
        />

        {/* The run filter reads as its own sentence rather than joining the filter list: it comes
            from the URL, not from a control on this page, so the reader needs to be told it is on
            at all before being told how to drop it. */}
        {runFilter === null ? null : (
          <p className="flex flex-wrap items-center gap-x-3 text-sm text-fg-2">
            <span>Showing run {runFilter.toLocaleString()}&rsquo;s jobs only.</span>
            <button
              type="button"
              onClick={() => {
                setRouteParams({ run: null });
              }}
              className="inline-flex min-h-11 items-center rounded-sm px-2 text-sm font-medium text-accent underline underline-offset-4 hover:text-fg"
            >
              Show all runs
            </button>
          </p>
        )}

        {/* Under the controls, because it filters the lists they describe — and only where there
            is a review job to filter. A reason narrows the Needs review section. */}
        {data.review.length === 0 && !reviewOnly ? null : (
          <div className="flex flex-wrap items-center gap-2">
          <ReasonChip
            label="Needs review"
            count={data.review.length}
            active={reviewOnly}
            onToggle={() => {
              toggleFacet("review");
            }}
          />
          <div
            role="group"
            aria-label="Filter by review reason"
            className="flex flex-wrap items-center gap-2"
          >
            <span className="label-micro text-fg-2">Review reason</span>
            {reasonCounts.map(({ reason, count }) => (
              <ReasonChip
                key={reason}
                label={REVIEW_REASON_LABELS[reason]}
                count={count}
                active={reasonFacet === reason}
                onToggle={() => {
                  toggleReason(reason);
                }}
              />
            ))}
          </div>
          </div>
        )}

        {newCount > 0 && stashed !== null ? (
          <p role="status" className="flex flex-wrap items-center gap-x-3 text-sm text-fg-2">
            <span className="tabular-nums">{newCount} newly delivered</span>
            <button
              type="button"
              onClick={() => {
                adopt(stashed);
              }}
              className="inline-flex min-h-11 items-center gap-1.5 rounded-sm px-2 text-sm font-medium text-accent underline underline-offset-4 hover:text-fg"
            >
              <Icon name="refresh" />
              Add them to the list
            </button>
          </p>
        ) : null}

        {/* The one sentence that answers "did my filter match anything", scoped to the list it is
            about and announced when it changes (SC 4.1.3). */}
        <p role="status" className="text-sm text-fg-2 tabular-nums">
          Showing {navList.length.toLocaleString()} of {laneTotal.toLocaleString()} in {lensLabel}
        </p>
      </div>

      {sessionEnd === null ? null : (
        <SessionDone
          kind={sessionEnd}
          count={session?.count ?? 0}
          keepGoingLabel={sessionEnd === "batch" && navList.length > 0 ? "Keep going" : null}
          onKeepGoing={() => {
            if (session !== null) setSession({ ...session, batch: null });
            startSession();
          }}
          onFinish={endSession}
        />
      )}

      <div className="grid gap-4 lg:grid-cols-[minmax(22rem,30rem)_minmax(0,1fr)] lg:items-start">
        {/* The job lists, and the keys that write with them, behind the sheet at the narrow tier. */}
        <div className="min-w-0" inert={sheetOpen}>
          {bothEmpty ? (
            <p className="rounded-md bg-surface p-6 text-sm text-fg-2 shadow-card">
              There are no jobs yet. A run has to deliver a prepared job before anything appears
              here — this is not a filter result.
            </p>
          ) : (
            <>
              {navList.length === 0 ? (
                <p className="rounded-md bg-surface p-6 text-sm text-fg-2 shadow-card">
                  No job in this list matches. {emptyHint}
                </p>
              ) : null}

              {showExplore ? (
                <section aria-labelledby="explore-heading">
                  <h2 id="explore-heading" className="mb-2 text-base text-fg">
                    {SECTION_CLEAR}
                  </h2>
                  {table("explore")}
                </section>
              ) : null}

              {showReview ? (
                /*
                 * Contained SEPARATELY from the apply list: the review reasons are exactly the
                 * shape that blanked this page once, and a failure here must not cost the reader
                 * the list they can act on.
                 */
                <div className={showExplore ? "mt-8" : undefined}>
                  <ErrorBoundary
                    title="The review list could not be drawn."
                    hint="The other list is unaffected and still works. These jobs are on disk too, in the queue directory's `_review` folder, so nothing about them is lost."
                    action="Draw the review list again"
                    resetKeys={[data]}
                  >
                    <section aria-labelledby="review-heading">
                      <h2 id="review-heading" className="mb-1 text-base text-fg">
                        Needs review
                      </h2>
                      <p className="mb-2 max-w-[72ch] text-sm text-fg-2">
                        {reviewLaneSentence(data.review)} Same split as the{" "}
                        <code className="font-mono text-fg-3">_review</code> folder.
                      </p>
                      {table("review")}
                    </section>
                  </ErrorBoundary>
                </div>
              ) : null}

              {showManual ? (
                <section
                  aria-labelledby="manual-heading"
                  className={showExplore || showReview ? "mt-8" : undefined}
                >
                  <h2 id="manual-heading" className="mb-2 text-base text-fg">
                    {SECTION_MOVED}
                  </h2>
                  {table("manual")}
                </section>
              ) : null}
            </>
          )}
        </div>

        {selected === null ? (
          /* Wide screens keep the workspace's place, so the page does not rearrange itself when a
             job is opened — and the empty workspace says where to start. */
          <aside
            aria-label="Job workspace"
            className="hidden rounded-lg border border-dashed border-control bg-surface/50 p-8 lg:sticky lg:top-0 lg:roomy:top-header lg:flex lg:min-h-40 lg:flex-col lg:justify-center lg:gap-2"
          >
            <h2 className="text-lg text-fg">
              {navList.length === 0 ? "No job to open" : "Select a job"}
            </h2>
            <p className="max-w-[44ch] text-sm text-fg-2">
              {navList.length === 0
                ? emptyHint
                : "Open a job to review its requirements, résumé, and application answers."}
            </p>
          </aside>
        ) : recordedPanel !== null && recordedPanel.row.posting_id === selected ? (
          <div
            id={PANE_ID}
            tabIndex={-1}
            role={sideBySide ? undefined : "dialog"}
            aria-modal={sideBySide ? undefined : true}
            aria-label="Application recorded"
            className="fixed inset-0 z-40 overflow-y-auto bg-surface lg:sticky lg:inset-auto lg:top-header lg:z-auto lg:rounded-lg lg:shadow-card"
          >
            <RecordedPanel
              company={recordedPanel.row.company}
              title={recordedPanel.row.title}
              hasNext={recordedPanel.nextId !== null}
              pending={recordedPanel.pending}
              onContinue={() => {
                const next = recordedPanel.nextId;
                setRecordedPanel(null);
                if (next === null) {
                  closeWorkspace();
                  return;
                }
                setActiveId(next);
                openAndFocus(next);
              }}
              onUndo={recordedPanel.undo}
              onBack={closeWorkspace}
            />
          </div>
        ) : (
          /*
           * The workspace reads more of the API surface than anything else on the page, so it is
           * the likeliest thing to meet a field the server stopped sending — and it is the easiest
           * to lose safely, because the list beside it is the part being worked through.
           *
           * The recovery action is CLOSE, not redraw: below `lg` this is a sheet, and `sheetOpen` is
           * derived from `selected`, so a failed workspace that stays selected holds `inert` on the
           * list behind it. Clearing `selected` releases the `inert` AND moves `resetKeys`.
           */
          <ErrorBoundary
            title="This job could not be drawn."
            hint="The list beside it is unaffected — close this one and pick another. The job's own résumé and notes are on disk in its queue folder either way."
            action="Close this job"
            onAction={() => {
              /* This click destroys the button that has focus — the boundary unmounts with the
                 workspace — and focus would fall to `<body>`. Back to the row that opened it. */
              const opener = selected;
              openLead(null);
              focusRow(opener);
            }}
            resetKeys={[selected]}
          >
            <DetailPane
              key={selected}
              detail={shownDetail}
              loading={detailLoading}
              error={shownError}
              answers={answers}
              onClose={closeWorkspace}
              onApplied={() => {
                const row = shownDetail?.row;
                if (row) act(row, "applied");
              }}
              onSkip={() => {
                const row = shownDetail?.row;
                if (row) act(row, "skipped");
              }}
              onReport={() => {
                const row = shownDetail?.row;
                if (row) act(row, "reported");
              }}
              onFollowUp={(date) => {
                const row = shownDetail?.row;
                if (row) followUp(row, date);
              }}
              onToast={(message, tone) => {
                push({ message, tone });
              }}
              revealSupported={data.meta?.reveal_supported ?? true}
              onApplyOpened={() => {
                const row = shownDetail?.row;
                if (row) noteApplyOpened(row);
              }}
              {...(shownDetail === null
                ? {}
                : {
                    related: relatedPostings(
                      shownDetail.row,
                      sortedApply.some((row) => row.posting_id === shownDetail.row.posting_id)
                        ? sortedApply
                        : sortedReview,
                    ),
                    onOpenRelated: goTo,
                  })}
              {...(navIndex === -1
                ? {}
                : {
                    position: `${String(navIndex + 1)} of ${navList.length.toLocaleString()}`,
                    ...(previousRow === undefined
                      ? {}
                      : {
                          onPrevious: () => {
                            goTo(previousRow);
                          },
                        }),
                    ...(nextRow === undefined
                      ? {}
                      : {
                          onNext: () => {
                            goTo(nextRow);
                          },
                        }),
                  })}
              {...(shownDetail === null ||
              !visible.some((row) => row.posting_id === shownDetail.row.posting_id)
                ? {}
                : {
                    companyCount: companyRows(shownDetail.row).length,
                    onSelectCompany: () => {
                      selectCompany(shownDetail.row);
                    },
                  })}
            />
          </ErrorBoundary>
        )}
      </div>

      {/*
        * The pipeline's own counts, one fold down. They are how the run decided — useful when
        * something looks wrong, and not what this page is for — so they sit under the work rather
        * than above it. Every cell is still a filter, and still labelled with what it counts.
        */}
      <details className="group rounded-md bg-surface shadow-card" inert={sheetOpen}>
        <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between gap-3 rounded-md px-4 text-sm font-medium text-fg-2 hover:text-fg [&::-webkit-details-marker]:hidden">
          Pipeline counts
          <Icon name="chevronDown" className="transition-transform group-open:rotate-180" />
        </summary>
        <div className="px-1 pb-2">
          <StatusBand
            counts={bandCounts}
            newSince={newTotal}
            reviewNote={`${reviewLaneSentence(data.review)} Click to show only this list.`}
            activeFacet={facet === null && reviewOnly ? "review" : facet}
            onToggleFacet={toggleFacet}
          />
        </div>
      </details>

      {/* Only while the job is still on the page: one decided some other way meanwhile, or drained
          by a refresh, has nothing left to ask about. */}
      {returnPrompt === null ||
      removed.has(returnPrompt.posting_id) ||
      ![...data.rows, ...data.review, ...(data.manual ?? [])].some(
        (row) => row.posting_id === returnPrompt.posting_id,
      ) ? null : (
        <ApplyReturnPrompt
          row={returnPrompt}
          onApplied={() => {
            act(returnPrompt, "applied");
          }}
          onDismiss={() => {
            const postingId = returnPrompt.posting_id;
            setReturnPrompt(null);
            // Below `lg` the open job is a sheet over an inert list, where a row cannot take
            // focus; the sheet itself is where the reader was.
            if (sheetOpen) document.getElementById(PANE_ID)?.focus();
            else focusRow(postingId);
          }}
        />
      )}
    </div>
  );
}
