import { describe, expect, it } from "vitest";

import { nightKind, runVerdict, usualFailed } from "../lib/runVerdict";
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
    const v = verdict({ boards_failed: 0 }, { scan: { ...runFunnel().scan, boards_failed: 0 } }, false);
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

  const compare = (failed: number, usual: number | null, over: Parameters<typeof runFunnel>[0] = {}, run = {}) =>
    runVerdict({
      run: runSummary({ ...finishedToday, boards_attempted: 5773, boards_failed: failed, ...run }),
      funnel: runFunnel(over),
      newest: true,
      usual,
      now: NOW,
    });

  it("says the usual number of failed boards is usual, and asks for nothing", () => {
    const gate = { ...runFunnel().gate, failed_open_batches: 0 } as ReturnType<typeof runFunnel>["gate"];
    const v = compare(106, 105, { gate });
    expect(v.label).toBe("Worked, with the usual gaps");
    expect(v.detail).toContain("106 of 5,773 boards failed, about as many as usual");
    expect(v.todo).toEqual([]);
    // A third more than usual is news, and so is any number with nothing to compare it with.
    for (const other of [compare(140, 105, { gate }), compare(106, null, { gate })]) {
      expect(other.label).toBe("Worked, with gaps");
      expect(other.todo.map((item) => item.target)).toEqual(["boards"]);
    }
  });

  it("does not let the usual gaps hide another problem, or a night that never came", () => {
    const base = runFunnel().gate;
    if (base === null) throw new Error("fixture has a gate");
    const skipped = compare(106, 105, { gate: { ...base, failed_open_batches: 2 } });
    expect(skipped.label).toBe("Worked, with gaps");
    expect(skipped.todo.map((item) => item.target)).toEqual(["judge"]);
    const old = compare(106, 105, { gate: { ...base, failed_open_batches: 0 } }, { finished: "2026-09-03T06:00:00+00:00" });
    expect(old.label).toBe("Did not run");
  });

  it("takes what is usual from the last five earlier runs of the same sort", () => {
    const run = (id: number, boards_failed: number | null, over = {}) =>
      runSummary({ id, kind: "delivery", incremental: false, boards_attempted: 5773, boards_failed, ...over });
    const nightly = run(20, 106);
    const runs = [
      run(21, 900),
      nightly,
      run(19, 80, { kind: "scan", incremental: true }),
      run(18, null, { incremental: true, boards_attempted: 0 }),
      run(17, 2, { finished: null }),
      run(17, 3, { status: "failed" }),
      run(17, 104),
      run(16, 300),
      run(15, 105),
      run(14, 103),
      run(13, 106),
      run(12, 1),
    ];
    // 104, 300, 105, 103, 106: the middle one. Not the later run, the scan, or the sixth back.
    expect(usualFailed(nightly, runs)).toBe(105);
    expect(usualFailed(nightly, [nightly])).toBeNull();
    // The oldest row on the list has only later ones to go by.
    expect(usualFailed(nightly, [run(21, 103), nightly])).toBe(103);
  });

  it("never judges a run by how many notes it wrote down", () => {
    const gate = { ...runFunnel().gate, failed_open_batches: 0 } as ReturnType<typeof runFunnel>["gate"];
    const errors = Array.from({ length: 144 }, (_, at) => `liveness: job ${String(at)} withheld as gone`);
    const nightly = compare(106, 105, { gate, errors });
    expect(nightly.label).toBe("Worked, with the usual gaps");
    expect(nightly.todo).toEqual([]);
  });

  it("reads a source that brought nothing as a gap, from the run's own flag", () => {
    const lane: ReturnType<typeof runFunnel>["lanes"][number] = {
      name: "boards-a", counts: {}, attempted: 40, resolved: 0, is_silent_outage: true, admitted: [], refused: [],
      search_pages: [], fetch_seconds: null, apply_seconds: null, stage_elapsed_seconds: null,
    };
    const gate = { ...runFunnel().gate, failed_open_batches: 0 } as ReturnType<typeof runFunnel>["gate"];
    const v = compare(106, 105, { gate, lanes: [lane] });
    expect(v.label).toBe("Worked, with gaps");
    expect(v.detail).toContain("boards-a brought nothing");
    expect(v.todo.map((item) => item.target)).toEqual(["path"]);
  });

  it("judges a scan and an upkeep run on their own row: neither keeps details", () => {
    const own = (over: Parameters<typeof runSummary>[0], usual: number | null = 79) =>
      runVerdict({ run: runSummary({ ...finishedToday, ...over }), funnel: "absent", newest: false, usual, now: NOW });
    const scan = { kind: "scan", incremental: true, boards_attempted: 4231 } as const;
    expect(own({ ...scan, boards_failed: 81 }).label).toBe("Worked, with the usual gaps");
    expect(own({ ...scan, boards_failed: 81 }).detail).toContain("81 of 4,231 boards failed, about as many as usual");
    expect(own({ ...scan, boards_failed: 400 }).label).toBe("Worked, with gaps");
    expect(own({ ...scan, boards_failed: null }).label).toBe("Not known");
    expect(own({ ...scan, boards_failed: 0, status: "failed" }).label).toBe("Failed");
    expect(own({ kind: "maintenance", boards_attempted: 0, boards_failed: null }).label).toBe("Finished");
    // A delivery does keep details, so a missing file is still not known.
    expect(own({ kind: "delivery", boards_failed: 0 }).label).toBe("Not known");
  });

  it("says an upkeep run made résumés, and brought no jobs", () => {
    const upkeep = (leads: number | null) =>
      verdict({ kind: "maintenance", boards_attempted: 0, boards_failed: null, leads }, "absent").detail;
    expect(upkeep(19)).toContain("Upkeep reads no boards. It made 19 résumés and brought no new jobs.");
    expect(upkeep(19)).not.toContain("delivers nothing");
    expect(upkeep(1)).toContain("It made 1 résumé and brought no new jobs.");
    expect(upkeep(0)).toContain("Upkeep reads no boards and delivers nothing.");
    expect(upkeep(null)).toContain("Upkeep reads no boards and delivers nothing.");
    const withDetails = verdict({ kind: "maintenance", boards_attempted: 0, boards_failed: 0, leads: 19 }, {}, false);
    expect(withDetails.detail).not.toContain("delivered 19 jobs");
    expect(withDetails.detail).toContain("and made 19 résumés. It brought no new jobs.");
  });

  it("reads a judge batch that failed open as a gap", () => {
    const base = runFunnel().gate;
    if (base === null) throw new Error("fixture has a gate");
    const v = verdict({ boards_failed: 0 }, { gate: { ...base, failed_open_batches: 1 } });
    expect(v.kind).toBe("gaps");
    expect(v.detail).toContain("1 batch of jobs was not reviewed");
  });

  it("reads missing details as Not known, never as clean", () => {
    for (const missing of ["absent", "unusable", "failed"] as const) {
      expect(verdict({ boards_failed: 0 }, missing).label).toBe("Not known");
    }
  });

  it("is not a clean Worked when neither the run nor its details know how many boards failed", () => {
    const unknownScan = { scan: { ...runFunnel().scan, boards_failed: null } };
    const v = verdict({ boards_failed: null }, unknownScan, false);
    expect(v.kind).toBe("unknown");
    expect(v.label).toBe("Not known");
    expect(v.detail).toContain("how many boards failed was not recorded");
    // The details alone are enough, in either direction.
    expect(
      verdict({ boards_failed: null }, { scan: { ...runFunnel().scan, boards_failed: 0 } }, false).label,
    ).toBe("Worked");
    expect(verdict({ boards_failed: 0 }, unknownScan, false).label).toBe("Worked");
  });

  it("does not ask for a failed-board count from a run that read no boards", () => {
    const noScan = { scan: { ...runFunnel().scan, ran: false, boards_failed: null } };
    expect(verdict({ boards_failed: null }, noScan, false).label).toBe("Worked");
  });

  it("keeps a real gap ahead of an unknown board count", () => {
    const base = runFunnel().gate;
    if (base === null) throw new Error("fixture has a gate");
    const v = verdict(
      { boards_failed: null },
      { scan: { ...runFunnel().scan, boards_failed: null }, gate: { ...base, failed_open_batches: 1 } },
      false,
    );
    expect(v.label).toBe("Worked, with gaps");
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
    expect(nightKind(runSummary({ boards_failed: 0 }), null)).toBe("worked");
    expect(nightKind(runSummary({ boards_failed: 2 }), null)).toBe("gaps");
    expect(nightKind(runSummary({ boards_failed: null }), null)).toBe("unknown");
    // A delivery reads no boards at all: there is no failed-board count to miss.
    expect(nightKind(runSummary({ boards_attempted: 0, boards_failed: null }), null)).toBe("worked");
    expect(nightKind(runSummary({ boards_failed: 106 }), 105)).toBe("usual");
    expect(nightKind(runSummary({ boards_failed: 140 }), 105)).toBe("gaps");
    // Where no board usually fails, one is news.
    expect(nightKind(runSummary({ boards_failed: 1 }), 0)).toBe("gaps");
  });
});
