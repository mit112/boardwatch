import { formatAge } from "../../lib/format";
import type { JobListProps } from "./contracts";
import { RecordList } from "./RecordList";

export { PAGE_SIZE } from "./RecordList";

/** The job list: what a job says on its row, and the four keys that act on it. */
export function JobList({ factOf, foldedCount, onAct, ...list }: JobListProps) {
  return (
    <RecordList
      {...list}
      itemOf={(row) => {
        const folded = foldedCount(row);
        return {
          id: row.posting_id,
          title: row.title,
          meta: [
            row.company,
            row.location,
            folded > 0 ? `+${String(folded)} ${folded === 1 ? "place" : "places"}` : null,
          ]
            .filter((part) => part != null && part !== "")
            .join(" \u00b7 "),
          when: formatAge(row.posted_days),
          fact: factOf(row),
        };
      }}
      keys={{
        o: (row) => {
          onAct("open-form", row);
        },
        a: (row) => {
          onAct("record", row);
        },
        s: (row) => {
          onAct("skip", row);
        },
        r: (row) => {
          onAct("report", row);
        },
      }}
    />
  );
}
