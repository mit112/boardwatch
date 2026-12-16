import { describe, expect, it } from "vitest";

import { nightKind, runVerdict } from "../lib/runVerdict";
import { runFunnel, runSummary } from "../test/rows";

const NOW = new Date("2026-09-05T12:00:00Z");
const finishedToday = { finished: "2026-09-05T06:31:52+00:00" };

function verdict(
  run: Parameters<typeof runSummary>[0],
  funnel: Parameters<typeof runFunnel>[0] | "absent" | "loading" | "failed" | "unusable",
  newest = true,
) {
  return runVerdict({
    run: runSummary({ ...finishedToday, ...run }),
    funnel: typeof funnel === "string" ? funnel : runFunnel(funnel),
    newest,
    now: NOW,
  });
}

describe("the run verdict", () => {
  it("is plain Worked only when nothing failed, nothing failed open and the counts add up", () => {
    const v = verdict({ boards_failed: 0 }, { scan: { ...runFunnel().scan, boards_failed: 0 } });
    expect(v.label).toBe("Worked");
    expect(v.todo).toEqual([]);
  });

  it("never reads a run with failed boards as plain Worked", () => {
    const v = verdict({ boards_failed: 3 }, {});
    expect(v.kind).toBe("gaps");
    expect(v.label).toBe("Worked, with gaps");
    expect(v.detail).toContain("3 of 124 boards failed");
    expect(v.todo.map((item) => item.target)).toContain("boards");
  });

  it("reads a judge batch that failed open as a gap", () => {
    const base = runFunnel().gate;
    if (base === null) throw new Error("fixture has a gate");
    const v = verdict({ boards_failed: 0 }, { gate: { ...base, failed_open_batches: 1 } });
    expect(v.kind).toBe("gaps");
    expect(v.detail).toContain("1 judge batch skipped its review");
  });

  it("reads a missing funnel as Unknown, never as clean", () => {
    for (const missing of ["absent", "unusable", "failed"] as const) {
      expect(verdict({ boards_failed: 0 }, missing).label).toBe("Unknown");
    }
  });

  it("reads a fatal or a failed status as Failed, and an unclosed run as Running", () => {
    expect(verdict({}, { fatal: "cohort incomplete" }).label).toBe("Failed");
    expect(verdict({ status: "failed" }, "absent").label).toBe("Failed");
    expect(verdict({ finished: null, status: "running" }, "absent").label).toBe("Running");
  });

  it("calls the newest run that finished more than 36 hours ago Did not run, and no older one", () => {
    const old = { finished: "2026-09-03T11:00:00+00:00", boards_failed: 0 };
    const clean = { scan: { ...runFunnel().scan, boards_failed: 0 } };
    expect(verdict(old, clean).label).toBe("Did not run");
    expect(verdict(old, clean, false).label).toBe("Worked");
    // 35 hours is still last night.
    expect(verdict({ finished: "2026-09-04T01:00:00+00:00", boards_failed: 0 }, clean).label).toBe(
      "Worked",
    );
  });

  it("words a night from its summary, and an unrecorded board count is Unknown, not Worked", () => {
    expect(nightKind(runSummary({ boards_failed: 0 }))).toBe("worked");
    expect(nightKind(runSummary({ boards_failed: 2 }))).toBe("gaps");
    expect(nightKind(runSummary({ boards_failed: null }))).toBe("unknown");
  });
});
