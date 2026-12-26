import { useMemo, type ReactNode, type Ref } from "react";

import type { QueueDetail } from "../../api/types";
import { checksOf } from "../../lib/jobChecks";
import type { JobCheck } from "../desk/contracts";
import { classifyRequirements } from "../../lib/jobStatus";
import { asides, dateWords, filingWords, payWords, placeWords, warnings } from "../../lib/jobWords";
import type { Job } from "../../lib/session";
import { theWork } from "../../lib/theWork";
import { knownTier, tierLine } from "../../lib/tiers";
import type { Parts } from "../../lib/viewChoices";
import { JobText } from "../JobText";
import { MoreMenu, type MenuItem } from "../MoreMenu";
import { Sleeve } from "./Sleeve";
import { TierTag } from "./TierTag";

const SKILLS_HAVE = 12;
const SKILLS_MISS = 6;
const CHECKS_SHOWN = 3;

const NOT_MET: Record<Exclude<JobCheck["state"], "met">, string> = {
  unmet: "Your profile does not meet this",
  unknown: "We could not confirm this from your profile",
};

function Skills({ detail }: { detail: QueueDetail }) {
  const { keywordsPresent: have, keywordsAbsent: miss } = useMemo(() => classifyRequirements(detail.requirements), [detail]);
  const total = have.length + miss.length;
  if (total === 0) {
    return (
      <section>
        <h2>Skills it names</h2>
        <p className="note">None that we recognise.</p>
      </section>
    );
  }
  const plain = (name: string): string => name.replace(/ \(.*\)/, "");
  return (
    <section>
      <h2>
        Skills it names<span>{`${String(have.length)} of ${String(total)} on your résumé`}</span>
      </h2>
      <ul className="chips">
        {have.slice(0, SKILLS_HAVE).map((item) => (
          <li key={item.requirement}>{plain(item.requirement)}</li>
        ))}
        {have.length > SKILLS_HAVE ? <li className="more">{`and ${String(have.length - SKILLS_HAVE)} more`}</li> : null}
        {miss.slice(0, SKILLS_MISS).map((item) => (
          <li key={item.requirement} className="no">
            {plain(item.requirement)}
            <span className="sr-only"> (not on your résumé)</span>
          </li>
        ))}
        {miss.length > SKILLS_MISS ? <li className="more">{`and ${String(miss.length - SKILLS_MISS)} not on it`}</li> : null}
      </ul>
    </section>
  );
}

function CheckFirst({ detail, more, onReadAll }: { detail: QueueDetail; more: string[]; onReadAll: () => void }) {
  const checks = useMemo(() => checksOf(detail), [detail]);
  const met = checks.filter((check) => check.state === "met").length;
  // A blocker before a question.
  const open = [...checks.filter((check) => check.state === "unmet"), ...checks.filter((check) => check.state === "unknown")];
  const lines = more.map((line) => (
    <p key={line} className="note">
      {line}
    </p>
  ));
  if (open.length === 0) {
    return (
      <section>
        <h2>Check first</h2>
        <p className="note">
          {checks.length === 0
            ? "We found no requirements in this job's text, so none were checked. Skim it before you apply."
            : met === 1
              ? "Nothing open. The one requirement we could read is met."
              : `Nothing open. The ${String(met)} requirements we could read are met.`}
        </p>
        {lines}
      </section>
    );
  }
  return (
    <section>
      <h2>
        Check first<span>{`${String(open.length)} open${met > 0 ? `, ${String(met)} met` : ""}`}</span>
      </h2>
      <ul>
        {open.slice(0, CHECKS_SHOWN).map((check) => (
          <li key={check.number} className="q">
            {check.quote === null ? check.headline : `“${check.quote.replace(/^[\s*•\-–]+/, "").replace(/\s+/g, " ")}”`}
            <small>{check.state === "met" ? "" : NOT_MET[check.state]}</small>
          </li>
        ))}
      </ul>
      {open.length > CHECKS_SHOWN ? (
        <button type="button" className="quiet" onClick={onReadAll}>
          {`${String(open.length - CHECKS_SHOWN)} more, marked in the full job`}
        </button>
      ) : null}
      {lines}
    </section>
  );
}

function Work({ detail, show, full, onFull }: { detail: QueueDetail; show: boolean; full: boolean; onFull: () => void }) {
  const body = detail.jd_body ?? "";
  const work = useMemo(() => theWork(body), [body]);
  const marks = useMemo(
    () => checksOf(detail).flatMap((check) => (check.span === null || check.state === "met" ? [] : [{ id: check.number, span: check.span }])),
    [detail],
  );
  if (body.trim() === "") {
    return (
      <section className="full">
        <h2>The work</h2>
        <p className="note">No text was saved for this job. Open the form to read it on the employer’s page.</p>
      </section>
    );
  }
  return (
    <section className="full">
      {full || !show ? null : (
        <>
          <h2>
            {work.found ? "The work" : "How it starts"}
            <span>in their words</span>
          </h2>
          <div className="peek">{work.text}</div>
        </>
      )}
      <button type="button" data-full aria-expanded={full} onClick={onFull}>
        {full ? "Hide the full job" : "Read the full job"}
      </button>
      {full ? <JobText body={body} marks={marks} activeCheck={null} onActiveCheck={() => undefined} /> : null}
    </section>
  );
}

export function OneJob({
  job,
  detail,
  error,
  onRetry,
  parts,
  applying,
  repeats,
  full,
  onFull,
  onAct,
  more,
  bar,
  kit,
  titleRef,
}: {
  job: Job;
  detail: QueueDetail | null;
  error: string | null;
  onRetry: () => void;
  parts: Parts;
  /** The form was opened and the reader has not said what came of it. */
  applying: boolean;
  /** How many more times this same job is listed in the session. */
  repeats: number;
  full: boolean;
  onFull: () => void;
  onAct: (what: "apply" | "applied" | "not-yet" | "skip" | "later") => void;
  more: MenuItem[];
  bar: ReactNode;
  kit: ReactNode;
  titleRef: Ref<HTMLHeadingElement>;
}) {
  const { row } = job;
  const pay = payWords(row.pay);
  const held = knownTier(row.job_tier);
  const facts = [placeWords(row), dateWords(job), job.site, job.filings > 0 ? filingWords(job.filings) : null];
  const act = (what: Parameters<typeof onAct>[0], label: string, main = false, title?: string) => (
    <button
      type="button"
      className={main ? "go" : "alt"}
      {...(title === undefined ? {} : { title })}
      onClick={() => {
        onAct(what);
      }}
    >
      {label}
    </button>
  );
  const alone = !(parts.skills && parts.check);
  return (
    <article className={parts.art ? "stage" : "stage noart"} aria-label="Job">
      {bar}
      <div className="hero">
        {parts.art ? <Sleeve company={row.company} /> : null}
        <div>
          {held === null ? null : (
            <p className="tier">
              <TierTag held={held} /> {tierLine(held)}
            </p>
          )}
          <p className="co">{row.company}</p>
          <h1 ref={titleRef} className="name" tabIndex={-1} title={row.title}>
            {row.title}
          </h1>
          <p className="facts">
            {pay === null ? null : <strong>{pay}</strong>}
            {facts.map((fact) => (fact === null ? null : <span key={fact}>{fact}</span>))}
          </p>
          {warnings(row).map((line) => (
            <p key={line} className="warn">
              {line}
            </p>
          ))}
          <div className="acts" role="group" aria-label="What to do with this job">
            {applying ? (
              <>
                {act("applied", "I applied", true, "Records the application (a)")}
                {act("apply", "Open the form again", false, "o")}
                {act("not-yet", "Not yet")}
              </>
            ) : (
              <>
                {act("apply", "Apply", true, "Opens the employer's form. Nothing is recorded (o)")}
                {act("skip", "Skip", false, "s")}
                {act("later", "Later", false, "Move it to the end of this session (l)")}
              </>
            )}
            <MoreMenu items={more} className="alt" below />
          </div>
        </div>
      </div>
      <div className={alone ? "below one" : "below"}>
        {applying ? kit : null}
        {detail !== null ? (
          <>
            {parts.skills ? <Skills detail={detail} /> : null}
            {parts.check ? <CheckFirst detail={detail} more={asides(row, repeats)} onReadAll={onFull} /> : null}
            <Work detail={detail} show={parts.work} full={full} onFull={onFull} />
          </>
        ) : error !== null ? (
          <div role="alert">
            <p>{error}</p>
            <button type="button" className="alt" onClick={onRetry}>
              Try again
            </button>
          </div>
        ) : (
          <p role="status" className="note">
            Reading the job…
          </p>
        )}
      </div>
    </article>
  );
}
