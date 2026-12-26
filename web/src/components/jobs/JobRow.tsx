import { ageWords, payWords, placeWords } from "../../lib/jobWords";
import type { Job } from "../../lib/session";
import { Sleeve } from "./Sleeve";
import { TierTag } from "./TierTag";

/** One job in a short list: its picture, its name, and what a reader compares by. */
export function JobRow({ job, onOpen }: { job: Job; onOpen: (id: number) => void }) {
  const { row, age } = job;
  return (
    <button
      type="button"
      className="row"
      data-job={job.id}
      onClick={() => {
        onOpen(job.id);
      }}
    >
      <Sleeve company={row.company} />
      <span className="who">
        <b>{row.title}</b>
        <span>
          <TierTag held={row.job_tier} />
          {`${row.company} · ${placeWords(row)}`}
        </span>
      </span>
      <span className="ends">
        <b>{payWords(row.pay) ?? ""}</b>
        <span>{age === null ? "" : ageWords(age)}</span>
      </span>
    </button>
  );
}
