import { useState, type ReactNode } from "react";

import type { Tier } from "../../api/types";
import { jobs as countOf, nice } from "../../lib/jobWords";
import { REMOTE, UNCLEAR } from "../../lib/places";
import {
  COMPANY_GROUPS,
  EMPTY,
  ORDERS,
  POOLS,
  STAFFING,
  STARTUPS,
  TYPED,
  UNSAID,
  blindSpots,
  companyName,
  isQuiet,
  kindName,
  kindsOf,
  pick,
  placeName,
  reasonName,
  same,
  tally,
  tierReasonName,
  wordsFor,
  type Ask,
  type Job,
  type Marks,
  type Order,
  type Part,
  type Pool,
  type Session,
  type Slot,
} from "../../lib/session";
import type { Saved } from "../../lib/sessionStore";
import { TIERS, TIER_ORDER, reasonsOf } from "../../lib/tiers";
import { JobRow } from "./JobRow";

type MarkSlot = "tier" | "tierWhy" | "work" | "site" | "co" | "place" | "why";

/* Quick picks add to the session or come off it; each touches only its own part. */
interface Quick {
  label: string;
  slot: Slot;
  on: (s: Session) => boolean;
  put: (s: Session, on: boolean) => Session;
  /** What some job must have for the pick to be offered. */
  needs?: "visa" | "tiers";
}
const markQuick = (label: string, slot: "tier" | "site" | "co", key: string, sign: 1 | -1 = 1, needs?: Quick["needs"]): Quick => ({
  label,
  slot,
  ...(needs === undefined ? {} : { needs }),
  on: (s) => s[slot][key] === sign,
  put: (s, on) => ({ ...s, [slot]: withMark(s[slot], key, on ? sign : null) }),
});
const QUICK: Quick[] = [
  ...TIER_ORDER.map((tier): Quick => {
    const quick = markQuick(TIERS[tier].label, "tier", tier, 1, "tiers");
    // A tier that is let go takes its reasons with it.
    return { ...quick, put: (s, on) => (on ? quick.put(s, on) : { ...quick.put(s, on), tierWhy: withoutReasonsOf(tier, s.tierWhy) }) };
  }),
  markQuick("Workday", "site", "Workday"),
  markQuick("LinkedIn", "site", "LinkedIn"),
  { label: "Last week", slot: "found", on: (s) => s.found === 7, put: (s, on) => ({ ...s, found: on ? 7 : 0 }) },
  { label: "Big visa sponsors", slot: "spon", needs: "visa", on: (s) => s.spon === 100, put: (s, on) => ({ ...s, spon: on ? 100 : 0 }) },
  markQuick("Startups", "co", STARTUPS),
  markQuick("No staffing firms", "co", STAFFING, -1, "visa"),
  { label: "Newest first", slot: "order", on: (s) => s.order === "new", put: (s, on) => ({ ...s, order: on ? "new" : "best" }) },
];

function withoutReasonsOf(tier: Tier, marks: Marks): Marks {
  const gone = new Set<string>(reasonsOf(tier));
  return Object.fromEntries(Object.entries(marks).filter(([reason]) => !gone.has(reason)));
}

function withMark(marks: Marks, key: string, sign: 1 | -1 | null): Marks {
  const next = { ...marks };
  if (sign === null) delete next[key];
  else next[key] = sign;
  return next;
}

/** One thing to choose, with how many jobs it would leave, and the way to rule it out. */
function Option({ label, count, sign, onSign }: { label: string; count: number; sign: 1 | -1 | undefined; onSign: (sign: 1 | -1 | null) => void }) {
  return (
    <div className={sign === 1 ? "opt in" : sign === -1 ? "opt out" : "opt"}>
      <button
        type="button"
        aria-pressed={sign === 1}
        onClick={() => {
          onSign(sign === 1 ? null : 1);
        }}
      >
        <b>{label}</b>
        <i>{nice(count)}</i>
      </button>
      <button
        type="button"
        className="not"
        aria-pressed={sign === -1}
        aria-label={`Not ${label}`}
        onClick={() => {
          onSign(sign === -1 ? null : -1);
        }}
      >
        Not
      </button>
    </div>
  );
}

function Choices<V extends string | number>({ value, options, onChoose }: { value: V; options: { value: V; label: string; count?: number }[]; onChoose: (value: V) => void }) {
  return (
    <div className="opts">
      {options.map((option) => (
        <div key={option.value} className={option.value === value ? "opt in" : "opt"}>
          <button
            type="button"
            aria-pressed={option.value === value}
            onClick={() => {
              onChoose(option.value);
            }}
          >
            <b>{option.label}</b>
            {option.count === undefined ? null : <i>{nice(option.count)}</i>}
          </button>
        </div>
      ))}
    </div>
  );
}

function Switch({ label, on, note, onToggle }: { label: string; on: boolean; note?: string; onToggle: () => void }) {
  return (
    <button type="button" className="sw" role="switch" aria-checked={on} onClick={onToggle}>
      <span>{label}</span>
      {note === undefined ? null : <span className="note">{note}</span>}
    </button>
  );
}

const byCount = (a: [string, number], b: [string, number]): number => b[1] - a[1] || a[0].localeCompare(b[0]);

function Panel({ slot, ask, onChange, onDone, sign, visaProblem }: {
  slot: Slot;
  ask: Ask;
  onChange: (next: Session) => void;
  onDone: () => void;
  sign: string;
  visaProblem: string | null;
}) {
  const { session } = ask;
  const [typed, setTyped] = useState("");
  const put = (patch: Partial<Session>) => {
    onChange({ ...session, ...patch });
  };
  const count = (patch: Partial<Session>): number => pick({ ...ask, session: { ...session, ...patch } }).length;
  /* How many jobs each choice would leave, over everything else the session asks for. */
  const counts = (part: Part, read: (job: Job) => string[], marks: Marks): [string, number][] => [
    ...new Map([...Object.keys(marks).map((key) => [key, 0] as const), ...tally(ask, part, read)]),
  ];
  const option = (part: MarkSlot, key: string, label: string, n: number) => (
    <Option
      key={key}
      label={label}
      count={n}
      sign={session[part][key]}
      onSign={(next) => {
        const tierWhy = part === "tier" && next !== 1 ? withoutReasonsOf(key as Tier, session.tierWhy) : session.tierWhy;
        put({ tierWhy, [part]: withMark(session[part], key, next) });
      }}
    />
  );
  const field = (label: string, placeholder: string, value: string, onInput: (value: string) => void) => (
    <input
      type="text"
      aria-label={label}
      placeholder={placeholder}
      value={value}
      onChange={(event) => {
        onInput(event.target.value);
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter") onDone();
        if (event.key !== "Escape") return;
        event.stopPropagation();
        event.currentTarget.blur();
      }}
    />
  );

  switch (slot) {
    case "pool": {
      const poolCount = (pool: Pool): number => count({ pool, why: {} });
      return (
        <>
          <h2>Which jobs</h2>
          <p className="note">Senior roles and the jobs set aside never mix with the ones to apply to.</p>
          <Choices<Pool>
            value={session.pool}
            options={(Object.keys(POOLS) as Pool[]).map((pool) => ({ value: pool, label: POOLS[pool].label, count: poolCount(pool) }))}
            onChoose={(pool) => {
              put({ pool, why: {} });
            }}
          />
          {session.pool === "aside" ? (
            <>
              <h2>Why they are set aside</h2>
              <div className="opts">
                {[
                  ...tally({ ...ask, session: { ...session, why: {} } }, undefined, (job) =>
                    job.row.review_reason == null ? [] : [job.row.review_reason],
                  ),
                ]
                  .sort(byCount)
                  .map(([key, n]) => option("why", key, reasonName(key), n))}
              </div>
            </>
          ) : null}
        </>
      );
    }
    case "tier": {
      const tiers = tally({ ...ask, session: { ...session, tierWhy: {} } }, "tier", (job) => (job.row.job_tier == null ? [] : [job.row.job_tier.tier]));
      const reasons = tally(ask, "tier", (job) => (job.row.job_tier == null ? [] : [job.row.job_tier.reason]));
      return (
        <>
          <h2>Which tier</h2>
          {TIER_ORDER.map((tier) => {
            const why = reasonsOf(tier);
            return (
              <div key={tier} className="tiers">
                <div className="opts">{option("tier", tier, TIERS[tier].label, tiers.get(tier) ?? 0)}</div>
                <p className="note">{TIERS[tier].note}</p>
                {session.tier[tier] !== 1 || why.length === 1 ? null : (
                  <div className="opts" role="group" aria-label={`Which ${TIERS[tier].label.toLowerCase()} jobs`}>
                    {why.map((reason) => option("tierWhy", reason, tierReasonName(reason), reasons.get(reason) ?? 0))}
                  </div>
                )}
              </div>
            );
          })}
        </>
      );
    }
    case "work":
      return (
        <>
          <h2>What kind of work</h2>
          <p className="note">Read from the title, which can name several kinds, or none.</p>
          <div className="opts">
            {counts("work", kindsOf, session.work)
              .sort((a, b) => Number(a[0] === UNSAID) - Number(b[0] === UNSAID) || byCount(a, b))
              .map(([key, n]) => option("work", key, kindName(key), n))}
          </div>
        </>
      );
    case "words":
      return (
        <>
          <h2>Words in the title</h2>
          <p className="note">Separate with commas. A minus sign leaves a word out: backend, ios, -test</p>
          {field("Words in the title", "backend, full stack, -java", session.words, (words) => {
            put({ words });
          })}
        </>
      );
    case "site":
      return (
        <>
          <h2>Where you apply</h2>
          <p className="note">Stay on one kind of form and get quick at it.</p>
          <div className="opts">
            {counts("site", (job) => [job.site], session.site).sort(byCount).map(([key, n]) => option("site", key, key, n))}
          </div>
        </>
      );
    case "co": {
      const groups = tally(ask, "co", (job) => COMPANY_GROUPS.filter((group) => group.has(job)).map((group) => group.key));
      const wanted = typed.trim().toLowerCase();
      const names = counts("co", (job) => [job.row.company], Object.fromEntries(Object.entries(session.co).filter(([key]) => !key.startsWith("#"))))
        .filter(([key, n]) => (wanted === "" ? session.co[key] !== undefined || n > 2 : key.toLowerCase().includes(wanted)))
        .sort((a, b) => Number(session.co[b[0]] !== undefined) - Number(session.co[a[0]] !== undefined) || byCount(a, b))
        .slice(0, 18);
      return (
        <>
          <h2>Which companies</h2>
          <p className="note">
            Startups are the ones posted on Y Combinator. A firm counts as staffing when its visa filings place many of its people at other
            companies, or when your own list names it.
          </p>
          <div className="opts">{COMPANY_GROUPS.map((group) => option("co", group.key, group.label, groups.get(group.key) ?? 0))}</div>
          <h2>Or by name</h2>
          {field("Find a company", "Find a company", typed, setTyped)}
          <div className="opts">
            {names.length === 0 ? <p className="note">No company by that name in this session.</p> : names.map(([key, n]) => option("co", key, companyName(key), n))}
          </div>
        </>
      );
    }
    case "spon":
      return (
        <>
          <h2>Visa history</h2>
          <p className="note">Counts US visa filings for computing jobs. A company with no record may still sponsor.</p>
          {visaProblem === null ? null : <p role="alert">{`The visa records could not be read, so no job shows any. ${visaProblem}`}</p>}
          <Choices
            value={session.spon}
            options={[
              [0, "Any history"], [1, "Has filed before"], [25, "25 or more filings"], [100, "100 or more filings"], [1000, "1,000 or more filings"],
            ].map(([value, label]) => ({ value: value as number, label: label as string, count: count({ spon: value as number }) }))}
            onChoose={(spon) => {
              put({ spon });
            }}
          />
        </>
      );
    case "place": {
      const wanted = typed.trim().toLowerCase();
      const states = counts("place", (job) => job.places, session.place)
        .filter(([key]) => wanted === "" || session.place[key] !== undefined || key.toLowerCase().includes(wanted))
        .sort((a, b) => Number(b[0] === REMOTE) - Number(a[0] === REMOTE) || Number(a[0] === UNCLEAR) - Number(b[0] === UNCLEAR) || byCount(a, b));
      const key = TYPED + wanted;
      const withText = (text: string): number =>
        tally(ask, "place", (job) => (job.placeText.includes(text) ? [text] : [])).get(text) ?? 0;
      return (
        <>
          <h2>Where the job is</h2>
          <p className="note">A job in several places counts for each.</p>
          {field("Find a place", "Find a state, or type a city", typed, setTyped)}
          <div className="opts">
            {wanted === "" || session.place[key] !== undefined ? null : option("place", key, `Any place with ${placeName(key)}`, withText(wanted))}
            {states.map(([name, n]) =>
              option(
                "place",
                name,
                name.startsWith(TYPED) ? `Any place with ${placeName(name)}` : name,
                name.startsWith(TYPED) ? withText(name.slice(TYPED.length)) : n,
              ),
            )}
          </div>
        </>
      );
    }
    case "found":
      return (
        <>
          <h2>How new</h2>
          <p className="note">Uses the posting date, or the day we found it when the employer gives none.</p>
          <Choices
            value={session.found}
            options={[[0, "Any time"], [1, "Since yesterday"], [3, "Last 3 days"], [7, "Last week"], [14, "Last 2 weeks"]].map(
              ([value, label]) => ({ value: value as number, label: label as string, count: count({ found: value as number }) }),
            )}
            onChoose={(found) => {
              put({ found });
            }}
          />
        </>
      );
    case "pay":
      return (
        <>
          <h2>Pay</h2>
          <p className="note">Looks at the top of the first range the job lists. An hourly rate counts as 2,080 hours a year.</p>
          <Choices
            value={session.pay}
            options={[0, 80, 100, 120, 150, 180].map((pay) => ({
              value: pay,
              label: pay === 0 ? "Any pay" : `${sign}${String(pay)}k or more`,
              count: count({ pay }),
            }))}
            onChoose={(pay) => {
              put({ pay });
            }}
          />
        </>
      );
    case "more": {
      const once = count({ repeats: true });
      const every = count({ repeats: false });
      return (
        <>
          <h2>Anything else</h2>
          <Switch
            label="Every requirement we read is met"
            on={session.clean}
            note={nice(count({ clean: true }))}
            onToggle={() => {
              put({ clean: !session.clean });
            }}
          />
          <Switch
            label="Show one of each repeated job"
            on={session.repeats}
            note={every > once ? `${nice(every - once)} repeats` : "no repeats"}
            onToggle={() => {
              put({ repeats: !session.repeats });
            }}
          />
          <h2>Skills on your résumé</h2>
          <Choices
            value={session.match}
            options={[[0, "Any match"], [50, "Half or more"], [75, "75% or more"], [90, "90% or more"]].map(([value, label]) => ({
              value: value as number,
              label: label as string,
              count: count({ match: value as number }),
            }))}
            onChoose={(match) => {
              put({ match });
            }}
          />
        </>
      );
    }
    case "order":
      return (
        <>
          <h2>What comes first</h2>
          <Choices<Order>
            value={session.order}
            options={(Object.keys(ORDERS) as Order[]).map((order) => ({
              value: order,
              label: ORDERS[order].label.charAt(0).toUpperCase() + ORDERS[order].label.slice(1),
            }))}
            onChoose={(order) => {
              put({ order });
            }}
          />
        </>
      );
  }
}

export function Filters({ ask, found, saved, hasTiers, hasKinds, hasVisa, visaProblem, sign, shown, onChange, onBegin, onSave, onDropSaved, onSeeAll }: {
  ask: Ask;
  /** The jobs of the session as it stands. */
  found: readonly Job[];
  saved: readonly Saved[];
  /** Whether any job has a tier. */
  hasTiers: boolean;
  /** Whether any title names a kind of work. */
  hasKinds: boolean;
  /** Whether any job says anything about visas or staffing. */
  hasVisa: boolean;
  visaProblem: string | null;
  sign: string;
  /** How many of the first jobs to list. */
  shown: number;
  onChange: (next: Session) => void;
  /** Start, or start at one job. */
  onBegin: (id?: number) => void;
  onSave: () => void;
  onDropSaved: (index: number) => void;
  onSeeAll: () => void;
}) {
  const { session } = ask;
  const [slot, setSlot] = useState<Slot>("site");
  const say = (part: Slot): ReactNode => (
    <button
      type="button"
      className={isQuiet(part, session) ? "dull" : ""}
      aria-expanded={slot === part}
      data-slot={part}
      onClick={() => {
        setSlot(part);
      }}
    >
      {wordsFor(part, session, sign)}
    </button>
  );
  const comma = (part: Slot): ReactNode => (
    <>
      <span className="nb">
        {say(part)},
      </span>{" "}
    </>
  );
  return (
    <section className="plan" aria-label="Choose your jobs">
      <h1 className="sr-only">Choose your jobs</h1>
      <div className="saved">
        {QUICK.filter((quick) => quick.needs === undefined || { visa: hasVisa, tiers: hasTiers }[quick.needs] || quick.on(session)).map((quick) => (
          <button
            key={quick.label}
            type="button"
            aria-pressed={quick.on(session)}
            onClick={() => {
              onChange(quick.put(session, !quick.on(session)));
              setSlot(quick.slot);
            }}
          >
            {quick.label}
          </button>
        ))}
        {same(session, EMPTY) ? null : (
          <button
            type="button"
            className="bare"
            onClick={() => {
              onChange(EMPTY);
            }}
          >
            Clear all
          </button>
        )}
      </div>
      {saved.length === 0 ? null : (
        <div className="saved">
          <b>Your sessions</b>
          {saved.map((entry, i) => (
            <span key={entry.name}>
              <button
                type="button"
                aria-pressed={same(entry.session, session)}
                onClick={() => {
                  onChange(entry.session);
                }}
              >
                {entry.name}
              </button>
              <button
                type="button"
                aria-label={`Delete ${entry.name}`}
                onClick={() => {
                  onDropSaved(i);
                }}
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      <p className="say">
        Show me {say("words")} {say("pool")} {hasTiers || !isQuiet("tier", session) ? <>in {comma("tier")}</> : null}
        {hasKinds || !isQuiet("work", session) ? <>doing {comma("work")}</> : null}
        on {say("site")} at {comma("co")}
        {hasVisa || visaProblem !== null || session.spon > 0 ? comma("spon") : null}
        {comma("place")}
        found {comma("found")}
        paying {comma("pay")}
        with {comma("more")}
        <span className="nb">{say("order")}.</span>
      </p>
      <div className="start">
        <button
          type="button"
          className="go"
          data-start
          disabled={found.length === 0}
          onClick={() => {
            onBegin();
          }}
        >
          {found.length === 0 ? "No job fits all of this" : `Start with ${countOf(found.length)}`}
        </button>
        <button type="button" className="alt" onClick={onSave}>
          Save this session
        </button>
      </div>
      {blindSpots(ask).map((spot) => {
        const one = spot.count === 1;
        return (
          <p key={spot.because[0]} className="left" data-blind={spot.part}>
            {`${countOf(spot.count)} left out because ${spot.because[one ? 0 : 1]}. `}
            {spot.include === undefined ? null : (
              <button
                type="button"
                onClick={() => {
                  onChange({ ...session, ...spot.include });
                }}
              >
                {one ? "Include it" : "Include them"}
              </button>
            )}
          </p>
        );
      })}
      {session.pay > 0 && session.loose ? (
        <p className="left">
          Jobs with no pay range we could find are included.{" "}
          <button
            type="button"
            onClick={() => {
              onChange({ ...session, loose: false });
            }}
          >
            Leave them out
          </button>
        </p>
      ) : null}
      <div className="two">
        <div className="panel">
          <Panel key={slot} slot={slot} ask={ask} onChange={onChange} onDone={onBegin} sign={sign} visaProblem={visaProblem} />
        </div>
        <div>
          {found.length === 0 ? (
            <p className="note">Loosen one part of the sentence above.</p>
          ) : (
            <>
              <h2>First up</h2>
              {found.slice(0, shown).map((job) => (
                <JobRow key={job.id} job={job} onOpen={onBegin} />
              ))}
              {found.length > shown ? (
                <button type="button" className="all" onClick={onSeeAll}>
                  {`See all ${nice(found.length)}`}
                </button>
              ) : null}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
