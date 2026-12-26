import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  manualMany,
  markNotSenior,
  revealFolder,
  skipMany,
  unmanualMany,
  unmarkNotSenior,
  unskipMany,
} from "../api/client";
import type { QueueRow } from "../api/types";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { AllJobs } from "../components/jobs/AllJobs";
import { Filters } from "../components/jobs/Filters";
import { Kit, type KitHandle } from "../components/jobs/Kit";
import { OneJob } from "../components/jobs/OneJob";
import { Sleeve } from "../components/jobs/Sleeve";
import { useAppliedToday } from "../hooks/useAppliedToday";
import { useHashRoute } from "../hooks/useHashRoute";
import { useHour } from "../hooks/useHour";
import { useHue } from "../hooks/useHue";
import { useJobDetail } from "../hooks/useJobDetail";
import { useQueueData } from "../hooks/useQueueData";
import { useRecordActions, type Decision, type Move } from "../hooks/useRecordActions";
import type { ToastRequest } from "../hooks/useToasts";
import { useWindowHeight } from "../hooks/useWindowHeight";
import { readDecided, withDecided, withoutDecided } from "../lib/decided";
import { errorMessage } from "../lib/errorMessage";
import { isoDaysFromToday } from "../lib/format";
import { jobs as countOf, nice, payWords } from "../lib/jobWords";
import { keep, readKept } from "../lib/kept";
import { openForm, readyForms } from "../lib/openForm";
import {
  GOLD,
  POOLS,
  after,
  aged,
  arrange,
  jobsOf,
  jumpTo,
  pick,
  putOff,
  same,
  shortName,
  signOf,
  type Ask,
  type Job,
  type Pool,
  type Session,
} from "../lib/session";
import { backToJobs, movesOf, setMoves, setSaved, setSession, useSessionState } from "../lib/sessionStore";
import { settleFirst, step } from "../lib/step";
import { togglePart, useViewChoices } from "../lib/viewChoices";

/*
 * The Jobs screen: one job at a time.
 *
 * What comes up is always `pick` for the current session, in `arrange`'s order: every undecided job
 * the session asks for and nothing else. No copy of the list is kept, so no path can leave a stale
 * one on screen. Opening a form records nothing; only "I applied" does.
 */

const FOLLOW_UP_DAYS = 7;

/** What the header says about the jobs, from here. */
export interface JobsFacts {
  today: number | null;
  pools: Partial<Record<Pool, number>>;
  /** Gold jobs waiting, as its own session would count them. */
  gold: number;
}

const isField = (target: EventTarget | null): boolean =>
  target instanceof HTMLElement &&
  (target.isContentEditable ||
    ["SELECT", "TEXTAREA"].includes(target.tagName) ||
    (target instanceof HTMLInputElement && target.type !== "checkbox"));

export function JobsPage({ push, onFacts }: { push: (request: ToastRequest) => void; onFacts: (facts: JobsFacts) => void }) {
  const [, , params, setParams] = useHashRoute();
  const stored = useSessionState();
  const { session, saved } = stored;
  const view = useViewChoices();
  const parts = view.parts[view.size];
  const height = useWindowHeight();

  const queue = useQueueData();
  const { data, loadError, removed, newCount, refetch } = queue;
  const hour = useHour();
  const { today, noteRecorded } = useAppliedToday(queue.tokenNonce);

  /* ---------------------------------------------------------------- the jobs, and the one shown */

  const listed = useMemo(() => (data === null ? [] : jobsOf(data, new Date())), [data]);
  const every = useMemo(() => aged(listed, hour), [listed, hour]);
  const open = useMemo(() => every.filter((job) => !removed.has(job.id)), [every, removed]);
  const [decidedKinds, setDecidedKinds] = useState(() => readDecided(Date.now()));
  const ask: Ask = useMemo(
    () => ({
      jobs: open,
      session,
      decided: new Map([...decidedKinds].map(([kind, held]) => [kind, held.map(({ id }) => id)])),
      run: params.run,
    }),
    [open, session, decidedKinds, params.run],
  );
  const moves = movesOf(stored);
  const list = useMemo(() => arrange(pick(ask), moves), [ask, moves]);

  /* The address names the job. One the session does not hold (a link from another page) is shown all
     the same, said to be outside it, and the session waits behind it. */
  const named = params.lead === null ? undefined : open.find((job) => job.id === params.lead);
  const inList = list.find((job) => job.id === params.lead);
  const visiting = inList === undefined && named !== undefined;
  const job: Job | null = named ?? list[0] ?? null;
  const jobId = job?.id ?? null;
  const show = useCallback(
    (id: number | null) => {
      setParams({ lead: id }, true);
    },
    [setParams],
  );
  useEffect(() => {
    if (data !== null && jobId !== params.lead) show(jobId);
  }, [data, jobId, params.lead, show]);

  const nextId = job === null ? null : visiting ? (list[0]?.id ?? null) : after(list, job.id);
  const { detail, error, retry, answers, answersError } = useJobDetail(data, jobId, nextId);

  const repeats = useMemo(() => {
    if (job === null) return 0;
    return pick({ ...ask, session: { ...session, repeats: false } }).filter((other) => other.kind === job.kind && other.id !== job.id).length;
  }, [ask, session, job]);

  /* ------------------------------------------------------------------------------- the screens */

  const [mode, setMode] = useState<"now" | "filters" | "list">("now");
  const [turn, setTurn] = useState(stored.turn);
  if (turn !== stored.turn) {
    setTurn(stored.turn);
    setMode("now");
  }
  const [full, setFull] = useState(false);
  /** Jobs whose form was opened here: each asks what came of it until it is answered. */
  const [opened, setOpened] = useState<ReadonlySet<number>>(() => {
    const held = readKept("opened");
    return new Set(Array.isArray(held) ? held.filter((id): id is number => typeof id === "number") : []);
  });
  useEffect(() => {
    keep("opened", [...opened]);
  }, [opened]);
  const applying = job !== null && opened.has(job.id);
  const title = useRef<HTMLHeadingElement>(null);
  const kit = useRef<KitHandle>(null);
  /** The session the filters were opened on, to tell on the way out whether it is another one now. */
  const openedOn = useRef(session);

  const [shownJob, setShownJob] = useState(jobId);
  if (shownJob !== jobId) {
    setShownJob(jobId);
    setFull(false);
  }

  useHue(mode === "now" ? (job?.row.company ?? null) : null);

  /* The cursor goes to the new job's title, never to a button of a job nobody has read yet. */
  const wantTitle = useRef(false);
  useEffect(() => {
    if (!wantTitle.current || title.current === null) return;
    wantTitle.current = false;
    title.current.focus({ preventScroll: true });
    title.current.closest(".stage")?.scrollTo?.({ top: 0 });
  });
  const goTo = useCallback(
    (id: number | null) => {
      wantTitle.current = true;
      show(id);
    },
    [show],
  );

  const pools = useMemo(() => {
    const counts: Partial<Record<Pool, number>> = {};
    for (const pool of Object.keys(POOLS) as Pool[]) counts[pool] = open.filter(POOLS[pool].has).length;
    return counts;
  }, [open]);
  const gold = useMemo(() => pick({ ...ask, session: GOLD, run: null }).length, [ask]);
  useEffect(() => {
    onFacts({ today, pools: data === null ? {} : pools, gold });
  }, [onFacts, today, data, pools, gold]);

  /* --------------------------------------------------------------------------- what can be undone */

  /** The last change started, and what `z` does about it, even after its message has gone. */
  const last = useRef<{ undo: () => void } | null>(null);
  const change = useCallback(() => {
    /** `z` was pressed before the answer: the undo runs as soon as there is one. */
    let asked = false;
    const mine = {
      undo: () => {
        asked = true;
        push({ message: "Still saving the last change. It will be undone as soon as it is saved" });
      },
    };
    last.current = mine;
    const forget = () => {
      if (last.current === mine) last.current = null;
    };
    return (request: ToastRequest) => {
      const { undo } = request;
      if (undo === undefined) {
        forget();
        push(request);
        return;
      }
      mine.undo = () => {
        forget();
        undo();
      };
      push({ ...request, undo: mine.undo });
      if (asked) mine.undo();
    };
  }, [push]);

  /** False once the reader has gone to another page: an undo that lands then must not bring them back. */
  const onPage = useRef(true);
  useEffect(() => {
    onPage.current = true;
    return () => {
      onPage.current = false;
    };
  }, []);
  const now = useRef({ ask, mode });
  useEffect(() => {
    now.current = { ask, mode };
  });
  const onBack = useCallback(
    (rows: readonly QueueRow[], why: "undo" | "failed") => {
      const ids = new Set(rows.map((row) => row.posting_id));
      setDecidedKinds((kinds) => withoutDecided(kinds, ids));
      const [row] = rows;
      if (why === "failed" || rows.length !== 1 || row === undefined) return;
      const back = every.find((entry) => entry.id === row.posting_id);
      // Asked of the whole session with the job in it, so that one of two repeats stays folded away.
      const holds = ({ id }: Job): boolean => {
        const { ask: asked } = now.current;
        const here = new Set(asked.jobs.map((entry) => entry.id)).add(id);
        const decided = new Map([...asked.decided].map(([kind, held]) => [kind, held.filter((other) => other !== id)]));
        return pick({ ...asked, jobs: every.filter((entry) => here.has(entry.id)), decided }).some((entry) => entry.id === id);
      };
      // The lists were read again since, so this job is on its way back with the next read.
      if (back === undefined || !onPage.current) push({ message: `Undone. ${row.title} is back in your jobs` });
      else if (holds(back)) {
        // Back where it was, and back on screen, as long as the reader is looking at one job.
        if (now.current.mode === "now") goTo(back.id);
      } else push({ message: `Undone. ${row.title} is back in your jobs, outside this session` });
    },
    [every, goTo, push],
  );
  const { act, move, followUp } = useRecordActions({ push, begin: change, queue, onRecorded: noteRecorded, onBack });
  const fail = (caught: unknown, fallback: string) => {
    push({ message: errorMessage(caught, fallback), tone: "error" });
  };

  /* ---------------------------------------------------------------------------- what can be done */

  const answered = (ids: ReadonlySet<number>) => {
    setOpened((current) => new Set([...current].filter((id) => !ids.has(id))));
  };
  /** Where the reader goes when these jobs leave. */
  const following = (leaving: ReadonlySet<number>): number | null => {
    if (job === null) return null;
    if (!leaving.has(job.id)) return job.id;
    return visiting ? (list.find((other) => !leaving.has(other.id))?.id ?? null) : after(list, job.id, leaving);
  };
  const decide = (kind: Decision) => {
    if (job === null) return;
    step(() => {
      const next = following(new Set([job.id]));
      if (!act(job.row, kind)) return;
      setDecidedKinds((kinds) => withDecided(kinds, [job], Date.now()));
      answered(new Set([job.id]));
      goTo(next);
    });
  };
  const moveJobs = (moving: readonly Job[], how: Omit<Move, "rows">): boolean => {
    const leaving = new Set(moving.map((entry) => entry.id));
    const next = following(leaving);
    if (!move({ ...how, rows: moving.map((entry) => entry.row) })) return false;
    if (how.kind === "skipped") setDecidedKinds((kinds) => withDecided(kinds, moving, Date.now()));
    answered(leaving);
    if (mode === "now" && job !== null && leaving.has(job.id)) goTo(next);
    else show(next);
    return true;
  };
  const skipSeveral = (moving: readonly Job[], done: (count: number) => string) =>
    moveJobs(moving, {
      kind: "skipped",
      write: () => skipMany(moving.map((entry) => entry.row.job_id)).then((response) => response.skipped ?? []),
      // A server older than the page names no failure.
      inverse: (ids) => unskipMany(ids).then((response) => response.failed ?? []),
      done,
    });
  const allByHand = (entries: readonly Job[]): boolean => entries.length > 0 && entries.every((entry) => entry.home === "hand");
  const byHand = (chosen: readonly Job[]) => {
    const out = allByHand(chosen);
    // A job already there is left out of a move into it, so Undo cannot take back an earlier move.
    const moving = out ? chosen : chosen.filter((entry) => entry.home !== "hand");
    const ids = moving.map((entry) => entry.row.job_id);
    return moveJobs(moving, {
      kind: "moved",
      write: () => (out ? unmanualMany : manualMany)(ids).then((response) => response.manual ?? []),
      inverse: (back) => (out ? manualMany : unmanualMany)(back).then((response) => response.failed ?? []),
      done: (count) => (out ? `Moved ${countOf(count)} out of Apply by hand` : `Moved ${countOf(count)} to Apply by hand`),
    });
  };
  const notSenior = (target: Job, mark: boolean) => {
    const { posting_id: id, job_id: jobKey, title: name } = target.row;
    moveJobs([target], {
      kind: "moved",
      write: () => (mark ? markNotSenior : unmarkNotSenior)(id).then(() => [jobKey]),
      inverse: () => (mark ? unmarkNotSenior : markNotSenior)(id).then(() => []),
      done: () => (mark ? `Not above your level: ${name}` : `Back to Senior roles: ${name}`),
    });
  };

  const apply = () => {
    if (job === null) return;
    const where = openForm(job.row.apply_url, view.applyPlace, view.size);
    if (where === null) {
      push({ message: "This job has no link to a form", tone: "error" });
      return;
    }
    step(() => {
      setOpened((current) => new Set(current).add(job.id));
    });
    push({ message: `${where}. Nothing is recorded yet` });
  };
  const later = () => {
    if (job === null || visiting) return;
    last.current = {
      undo: () => {
        last.current = null;
        if (!same(now.current.ask.session, session)) return;
        step(() => {
          setMoves(moves);
          if (now.current.mode === "now") goTo(job.id);
        });
      },
    };
    step(() => {
      const next = after(list, job.id);
      setMoves(putOff(moves, job.id));
      goTo(next);
    });
  };
  const walk = (by: 1 | -1) => {
    const next = visiting ? list[0] : list[list.findIndex((entry) => entry.id === jobId) + by];
    if (next === undefined) return;
    step(() => {
      goTo(next.id);
    });
  };
  /** Show one job now: it comes to the front, and every job passed stays behind it. */
  const jump = (id: number) => {
    step(() => {
      setMoves(jumpTo(moves, id));
      setMode("now");
      goTo(id);
    });
  };

  /** Leaving the one job, for the filters or the list. Between those two the session stays the one left. */
  const leaveJob = () => {
    if (mode === "now") openedOn.current = session;
  };
  const openFilters = () => {
    leaveJob();
    step(() => {
      setMode("filters");
    });
  };
  /** Back to one job, from the filters or the list: in another session, at its first job. */
  const oneJob = () => {
    if (same(openedOn.current, session)) {
      step(() => {
        setMode("now");
        wantTitle.current = true;
      });
    } else begin();
  };
  const begin = (id?: number) => {
    if (id !== undefined) {
      jump(id);
      return;
    }
    step(() => {
      setMode("now");
      goTo(list[0]?.id ?? null);
    });
  };
  const seeAll = () => {
    leaveJob();
    step(() => {
      setMode("list");
    });
  };

  const save = () => {
    const name = shortName(session, sign);
    if (saved.some((entry) => same(entry.session, session))) {
      push({ message: "You already saved this session" });
      return;
    }
    if (setSaved([...saved, { name, session }])) push({ message: `Saved: ${name}` });
    else push({ message: "This browser would not store the session. Storage is disabled or full.", tone: "error" });
  };
  const dropSaved = (index: number) => {
    const gone = saved[index];
    if (gone === undefined) return;
    const rest = saved.filter((_, i) => i !== index);
    setSaved(rest);
    change()({
      message: `Deleted: ${gone.name}`,
      undo: () => {
        setSaved([...rest.slice(0, index), gone, ...rest.slice(index)]);
      },
    });
  };

  /* ------------------------------------------------------------------------------------- the keys */

  useEffect(settleFirst, []);
  useEffect(readyForms, []);
  const onKey = useRef<(event: KeyboardEvent) => void>(() => undefined);
  useEffect(() => {
    onKey.current = (event) => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
      // A held Enter or Space presses whatever has the focus by then.
      if (event.repeat && (event.key === "Enter" || event.key === " ") && !isField(event.target)) {
        event.preventDefault();
        return;
      }
      if (isField(event.target) || data === null) return;
      if (document.querySelector('[role="menu"], [popover]:popover-open') !== null) return;
      const { key } = event;
      if (key === "f" || key === "/") {
        event.preventDefault();
        if (mode === "filters") oneJob();
        else openFilters();
      } else if (key === "z" && !event.repeat) last.current?.undo();
      else if (mode !== "now") {
        if (key === "Escape") oneJob();
      } else if (key === "j") walk(1);
      else if (key === "k") walk(-1);
      else if (key === "u") {
        step(() => {
          togglePart("next");
        });
      } else if (event.repeat || job === null) return;
      else if (key === "o") apply();
      else if (key === "a") decide("applied");
      else if (key === "s") decide("skipped");
      else if (key === "l") later();
      else if (key === "d") setFull((was) => !was);
      else if (applying && /^[1-9]$/.test(key)) kit.current?.copyNth(Number(key));
    };
  });
  useEffect(() => {
    const listen = (event: KeyboardEvent) => {
      onKey.current(event);
    };
    window.addEventListener("keydown", listen);
    return () => {
      window.removeEventListener("keydown", listen);
    };
  }, []);

  /* --------------------------------------------------------------------------------- what is drawn */

  const sign = signOf(every);
  const hasTiers = useMemo(() => every.some(({ row }) => row.job_tier != null), [every]);
  const hasKinds = useMemo(() => every.some(({ row }) => (row.kinds ?? []).length > 0), [every]);
  const hasVisa = useMemo(() => every.some(({ row }) => row.sponsor_seen != null || row.staffing != null), [every]);

  if (loadError !== null) {
    return (
      <div className="jobs solo">
        <div role="alert" className="stage">
          <h1>The jobs could not be loaded.</h1>
          <p className="note">{loadError}</p>
          <div className="acts">
            <button type="button" className="go" onClick={queue.retry}>
              Try again
            </button>
          </div>
        </div>
      </div>
    );
  }
  if (data === null) {
    return (
      <div className="jobs solo">
        <p role="status" className="stage note">
          Loading your jobs…
        </p>
      </div>
    );
  }

  const problems = [
    data.apply_routes?.problem == null ? null : `Some jobs may be in the wrong list: ${data.apply_routes.problem}`,
    data.job_tiers?.problem == null ? null : `Some jobs may be in the wrong tier: ${data.job_tiers.problem}`,
    session.pool === "jobs" && !(stored.before !== null && same(session, GOLD)) ? null : (
      <button key="back" type="button" className="quiet" onClick={() => { step(() => { backToJobs(); show(null); wantTitle.current = true; }); }}>
        {session.pool === "jobs" ? "Back to your session" : "Back to the jobs to apply to"}
      </button>
    ),
  ];
  const bar = (
    <div className="sess">
      <button type="button" title="Change what comes up (f)" onClick={openFilters}>
        {shortName(session, sign)}
      </button>
      {params.run === null ? null : (
        <span>
          {`From run ${String(params.run)}`}
          <button
            type="button"
            className="quiet"
            onClick={() => {
              setParams({ run: null }, true);
            }}
          >
            Every run
          </button>
        </span>
      )}
      {visiting ? (
        <span role="status">
          This job is outside your session.
          <button
            type="button"
            className="quiet"
            onClick={() => {
              begin();
            }}
          >
            Go to your session
          </button>
        </span>
      ) : (
        <span data-left>{`${nice(list.length)} left`}</span>
      )}
      {mode === "list" ? (
        <button type="button" className="quiet" onClick={oneJob}>
          One at a time
        </button>
      ) : list.length > 0 ? (
        <button type="button" className="quiet" onClick={seeAll}>
          See all
        </button>
      ) : null}
      {newCount > 0 ? (
        <button type="button" className="quiet" onClick={refetch}>
          {`Add ${nice(newCount)} new`}
        </button>
      ) : null}
      {problems.map((problem) => (typeof problem === "string" ? <span key={problem} role="alert">{problem}</span> : problem))}
    </div>
  );

  if (mode === "filters") {
    return (
      <div className="jobs solo">
        <Filters
          ask={ask}
          found={list}
          saved={saved}
          hasTiers={hasTiers}
          hasKinds={hasKinds}
          hasVisa={hasVisa}
          visaProblem={data.sponsors?.problem ?? null}
          sign={sign}
          shown={view.size === "half" ? 4 : Math.max(4, Math.min(8, Math.floor((height - 640) / 80)))}
          onChange={(next: Session) => {
            setSession(next);
          }}
          onBegin={begin}
          onSave={save}
          onDropSaved={dropSaved}
          onSeeAll={seeAll}
        />
      </div>
    );
  }
  if (mode === "list") {
    return (
      <div className="jobs solo">
        <AllJobs
          list={list}
          bar={bar}
          allByHand={allByHand}
          onOpen={jump}
          onSkip={(chosen) => skipSeveral(chosen, (count) => `Skipped ${countOf(count)}`)}
          onByHand={byHand}
        />
      </div>
    );
  }
  if (job === null) {
    return (
      <div className="jobs solo">
        <section className="stage" aria-label="Job">
          {bar}
          <h1 ref={title} tabIndex={-1}>
            {open.length === 0 ? "Nothing to apply to right now." : "That’s everything in this session."}
          </h1>
          <div className="acts">
            <button type="button" className="go" onClick={openFilters}>
              Choose what’s next
            </button>
          </div>
        </section>
      </div>
    );
  }

  const { row } = job;
  const sameCompany = list.filter((entry) => entry.row.company === row.company);
  const more = [
    row.follow_up == null
      ? {
          label: `Follow up in ${String(FOLLOW_UP_DAYS)} days`,
          onSelect: () => {
            followUp(row, isoDaysFromToday(FOLLOW_UP_DAYS));
          },
        }
      : {
          label: "Clear the follow-up",
          onSelect: () => {
            followUp(row, null);
          },
        },
    ...(sameCompany.length > 1
      ? [
          {
            label: `Skip all ${String(sameCompany.length)} at ${row.company}`,
            onSelect: () => {
              skipSeveral(sameCompany, (count) => `Skipped ${countOf(count)} at ${row.company}`);
            },
          },
        ]
      : []),
    {
      label: job.home === "hand" ? "Move out of Apply by hand" : "Move to Apply by hand",
      onSelect: () => {
        byHand([job]);
      },
    },
    ...(job.home === "senior"
      ? [{ label: "Not above my level", onSelect: () => { notSenior(job, true); } }]
      : row.marked_not_senior === true
        ? [{ label: "Move back to Senior roles", onSelect: () => { notSenior(job, false); } }]
        : []),
    {
      label: "Report a wrong reading",
      onSelect: () => {
        decide("reported");
      },
    },
  ];
  const at = list.findIndex((entry) => entry.id === job.id);
  const upNext = list.slice(at + 1, at + 1 + Math.max(3, Math.floor((height - 340) / 80)));
  return (
    <div className={parts.next ? "jobs" : "jobs solo"}>
      <ErrorBoundary
        title="This job could not be drawn."
        hint="The others still work: press j for the next one."
        action="Draw it again"
        resetKeys={[job.id, detail]}
      >
      <OneJob
        job={job}
        detail={detail}
        error={error}
        onRetry={retry}
        parts={parts}
        applying={applying}
        repeats={repeats}
        full={full}
        onFull={() => {
          setFull((was) => !was);
        }}
        onAct={(what) => {
          if (what === "apply") apply();
          else if (what === "applied") decide("applied");
          else if (what === "skip") decide("skipped");
          else if (what === "later") later();
          else
            step(() => {
              answered(new Set([job.id]));
              wantTitle.current = true;
            });
        }}
        more={more}
        bar={bar}
        titleRef={title}
        kit={
          parts.kit ? (
            <Kit
              ref={kit}
              row={row}
              answers={answers}
              answersError={answersError}
              canReveal={data.meta?.reveal_supported ?? true}
              onReveal={() => {
                void revealFolder(row.posting_id)
                  .then((response) => {
                    if (!response.ok) push({ message: response.reason ?? "Could not open the folder.", tone: "error" });
                  })
                  .catch((caught: unknown) => {
                    fail(caught, "Could not open the folder.");
                  });
              }}
              onCopied={(what) => {
                push({ message: `Copied ${what}`, ttlMs: 2_000 });
              }}
              onFail={(message) => {
                push({ message, tone: "error" });
              }}
            />
          ) : null
        }
      />
      </ErrorBoundary>
      {parts.next ? (
        <aside aria-label="Up next">
          <h2>Up next</h2>
          <ol className="queue">
            {upNext.map((entry) => (
              <li key={entry.id}>
                <button
                  type="button"
                  data-job={entry.id}
                  onClick={() => {
                    jump(entry.id);
                  }}
                >
                  <Sleeve company={entry.row.company} />
                  <span className="who">
                    <b>{entry.row.title}</b>
                    <span>{[entry.row.company, payWords(entry.row.pay)].filter((part) => part !== null).join(" · ")}</span>
                  </span>
                </button>
              </li>
            ))}
          </ol>
          {upNext.length === 0 ? <p className="note">Nothing after this one.</p> : null}
        </aside>
      ) : null}
    </div>
  );
}
