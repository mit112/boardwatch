import { vi } from "vitest";

import type * as client from "../api/client";
import type { QueueDetail, QueueRow } from "../api/types";
import { queueResponse } from "./rows";

/*
 * A small server for the Jobs screen's tests: it keeps what was decided, answers the queue without
 * those jobs, and can be slow or refuse. The screen is tested against it over the real hooks.
 */

type Client = typeof client;
export type Lane = "rows" | "review" | "manual";

export interface JobsServer {
  /** Jobs decided, by posting id. */
  decided: Map<number, "applied" | "skipped" | "reported">;
  /** Milliseconds each answer takes, asked for once a call. */
  wait: (call: "read" | "write") => number;
  /** Whether the next write is refused. */
  refuse: () => boolean;
  /** Every write that reached the server, in order. */
  writes: string[];
  lanes: Record<Lane, QueueRow[]>;
}

export function serveJobs(client: Client, lanes: Partial<Record<Lane, QueueRow[]>>): JobsServer {
  const server: JobsServer = {
    decided: new Map(),
    wait: () => 0,
    refuse: () => false,
    writes: [],
    lanes: { rows: [], review: [], manual: [], ...lanes },
  };
  const every = (): QueueRow[] => [...server.lanes.rows, ...server.lanes.review, ...server.lanes.manual];
  const later = <T,>(ms: number, answer: () => T): Promise<T> =>
    new Promise((resolve, reject) => {
      setTimeout(() => {
        try {
          resolve(answer());
        } catch (error) {
          reject(error instanceof Error ? error : new Error("failed"));
        }
      }, ms);
    });
  const open = (rows: QueueRow[]) => rows.filter((row) => !server.decided.has(row.posting_id));
  /* Read at once and answered late, as over a slow connection: the answer can be older than a write. */
  vi.mocked(client.getQueue).mockImplementation(() => {
    const answer = {
      ...queueResponse(open(server.lanes.rows), open(server.lanes.review)),
      manual: open(server.lanes.manual),
    };
    return later(server.wait("read"), () => answer);
  });
  vi.mocked(client.getDetail).mockImplementation((id: number) => {
    const row = every().find((entry) => entry.posting_id === id);
    if (row === undefined) return Promise.reject(new Error("no such job"));
    const detail: QueueDetail = {
      row, jd_body: `Text of ${row.title}.`, requirements: [], board_target: null,
    };
    return later(0, () => detail);
  });
  const write = <T,>(name: string, change: () => T): Promise<T> => {
    const refused = server.refuse();
    return later(server.wait("write"), () => {
      if (refused) throw new Error("The store is busy.");
      server.writes.push(name);
      return change();
    });
  };
  const one = (name: string, kind: "applied" | "skipped" | "reported") => (id: number) =>
    write(`${name} ${String(id)}`, () => {
      const outcome = server.decided.has(id) ? "unchanged" : "created";
      server.decided.set(id, kind);
      return { outcome, job_id: 1 } as never;
    });
  const back = (name: string) => (id: number) =>
    write(`${name} ${String(id)}`, () => {
      server.decided.delete(id);
      return { outcome: "created", job_id: 1 } as never;
    });
  vi.mocked(client.markApplied).mockImplementation(one("apply", "applied"));
  vi.mocked(client.markSkipped).mockImplementation(one("skip", "skipped"));
  vi.mocked(client.report).mockImplementation(one("report", "reported"));
  vi.mocked(client.unapply).mockImplementation(back("unapply"));
  vi.mocked(client.unskip).mockImplementation(back("unskip"));
  vi.mocked(client.unreport).mockImplementation(back("unreport"));
  const byJob = (ids: number[]) => every().filter((row) => ids.includes(row.job_id));
  vi.mocked(client.skipMany).mockImplementation((ids) =>
    write(`skipMany ${ids.join()}`, () => {
      const fresh = byJob(ids).filter((row) => !server.decided.has(row.posting_id));
      for (const row of fresh) server.decided.set(row.posting_id, "skipped");
      return { skipped: fresh.map((row) => row.job_id), failed: [] } as never;
    }),
  );
  vi.mocked(client.unskipMany).mockImplementation((ids) =>
    write(`unskipMany ${ids.join()}`, () => {
      const gone = byJob(ids).filter((row) => server.decided.get(row.posting_id) === "applied").map((row) => row.job_id);
      for (const row of byJob(ids)) if (!gone.includes(row.job_id)) server.decided.delete(row.posting_id);
      return { skipped: ids.filter((id) => !gone.includes(id)), failed: gone } as never;
    }),
  );
  const shift = (name: string, from: Lane, to: Lane) => (ids: number[]) =>
    write(`${name} ${ids.join()}`, () => {
      const moving = server.lanes[from].filter((row) => ids.includes(row.job_id));
      server.lanes = {
        ...server.lanes,
        [from]: server.lanes[from].filter((row) => !moving.includes(row)),
        [to]: [...server.lanes[to], ...moving],
      };
      return { manual: moving.map((row) => row.job_id), failed: [] } as never;
    });
  vi.mocked(client.manualMany).mockImplementation(shift("manualMany", "rows", "manual"));
  vi.mocked(client.unmanualMany).mockImplementation(shift("unmanualMany", "manual", "rows"));
  return server;
}
