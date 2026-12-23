import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow } from "../api/types";
import { serveJobs, type JobsServer, type Lane } from "../test/jobsServer";
import { appliedResponse, appliedRow, queueRow, withoutFields } from "../test/rows";

/*
 * The Jobs screen over the real hooks: what the reader does, what is written because of it, and where
 * the cursor is afterwards. What comes up, and in what order, is `jobsTrust.test.tsx`.
 */
vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(), getApplied: vi.fn(), getDetail: vi.fn(), getAnswers: vi.fn(),
  getRuns: vi.fn(() => Promise.reject(new Error("not needed"))),
  getCompanions: vi.fn(() => Promise.reject(new Error("not needed"))),
  getVersion: vi.fn(() => Promise.reject(new Error("not needed"))),
  markApplied: vi.fn(), markSkipped: vi.fn(), unskip: vi.fn(), unapply: vi.fn(), report: vi.fn(), unreport: vi.fn(),
  setFollowUp: vi.fn(), clearFollowUp: vi.fn(), skipMany: vi.fn(), unskipMany: vi.fn(), manualMany: vi.fn(),
  unmanualMany: vi.fn(), markNotSenior: vi.fn(), unmarkNotSenior: vi.fn(), revealFolder: vi.fn(), openPdf: vi.fn(),
}));

import * as client from "../api/client";
import { App } from "../App";

const NOW = new Date("2026-12-21T15:00:00");

async function pass(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}
const key = (name: string, init: KeyboardEventInit = {}): void => {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: name, ...init });
};
const press = async (name: string): Promise<void> => {
  key(name);
  await pass(700);
};
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const title = (): string | null => screen.getByRole("heading", { level: 1 }).textContent;
const left = (): string | undefined => document.querySelector("[data-left]")?.textContent;
const named = (...names: string[]): QueueRow[] =>
  names.map((name) => queueRow({ title: `${name} job`, company: `${name} Co`, apply_url: "https://jobs.example/1" }));

/** In steps: an effect runs when `act` ends, and it is what starts the next request. */
async function start(): Promise<void> {
  for (let i = 0; i < 3; i += 1) await pass(20);
}
async function open(lanes: Partial<Record<Lane, QueueRow[]>>): Promise<JobsServer> {
  const server = serveJobs(client, lanes);
  render(<App />);
  await start();
  return server;
}

let openTab: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  vi.useFakeTimers({ now: NOW });
  window.location.hash = "#/queue";
  openTab = vi.spyOn(window, "open").mockReturnValue(null);
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  window.location.hash = "";
});

describe("deciding", () => {
  it("skips once, shows the next job, puts the cursor on its title, and one Undo brings the job back", async () => {
    const server = await open({ rows: named("A", "B", "C") });
    expect(title()).toBe("A job");
    fireEvent.click(button("Skip"));
    await pass(700);
    expect(title()).toBe("B job");
    expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1 }));
    expect(left()).toBe("2 left");
    fireEvent.click(button("Undo"));
    await pass(700);
    expect(title()).toBe("A job");
    expect(left()).toBe("3 left");
    expect(server.writes.map((write) => write.split(" ")[0])).toEqual(["skip", "unskip"]);
  });

  it("walking and opening the filters write nothing", async () => {
    const server = await open({ rows: named("A", "B", "C") });
    for (const name of ["j", "j", "k", "l", "d", "f", "Escape", "u"]) await press(name);
    expect(server.writes).toEqual([]);
  });

  it("a second press lands on no job while the first one's job is leaving", async () => {
    const server = await open({ rows: named("A", "B", "C") });
    key("s");
    key("s");
    key("a");
    await pass(300);
    fireEvent.click(button("Skip"));
    await pass(1);
    expect(title()).toBe("B job");
    await pass(400);
    expect(server.writes).toHaveLength(1);
    await press("s");
    expect(server.writes).toHaveLength(2);
  });

  it.each(["s", "a", "o", "l", "z"])("a held %s acts once at most", async (name) => {
    const server = await open({ rows: named("A", "B", "C", "D") });
    key(name, { repeat: true });
    await pass(700);
    expect(server.writes).toEqual([]);
    expect(openTab).not.toHaveBeenCalled();
    expect(title()).toBe("A job");
  });

  it("a letter with Cmd, Ctrl or Alt, or typed into a field, decides nothing", async () => {
    const server = await open({ rows: named("A", "B") });
    for (const held of [{ metaKey: true }, { ctrlKey: true }, { altKey: true }]) for (const name of ["a", "s"]) key(name, held);
    await press("f");
    fireEvent.click(document.querySelector("[data-slot=words]") as HTMLElement);
    const field = screen.getByRole("textbox", { name: "Words in the title" });
    field.focus();
    for (const name of ["a", "s", "z"]) fireEvent.keyDown(field, { key: name });
    await pass(700);
    expect(server.writes).toEqual([]);
  });

  it("puts the job back and says so when the write fails, and leaves the reader where they are", async () => {
    const server = await open({ rows: named("A", "B", "C") });
    server.refuse = () => true;
    await press("a");
    expect(screen.getByText(/Could not record the application for A Co\. Nothing was saved/)).toBeTruthy();
    expect(title()).toBe("B job");
    expect(left()).toBe("3 left");
    expect(server.decided.size).toBe(0);
  });

  it("counts an application only once the server said yes, and takes it off again with Undo", async () => {
    vi.mocked(client.getApplied).mockResolvedValue(
      appliedResponse([appliedRow({ posting_id: 9_001, status: "applied", submitted_at: "2026-12-21T09:00:00" })]),
    );
    const server = await open({ rows: named("A", "B") });
    server.wait = () => 1_000;
    expect(screen.getByText("1 applied today")).toBeTruthy();
    key("a");
    await pass(500);
    expect(screen.getByText("1 applied today")).toBeTruthy();
    await pass(600);
    expect(screen.getByText("2 applied today")).toBeTruthy();
    key("z");
    key("z"); // the same Undo, pressed twice
    await pass(1_100);
    expect(screen.getByText("1 applied today")).toBeTruthy();
    expect(server.writes.map((write) => write.split(" ")[0])).toEqual(["apply", "unapply"]);
  });

  it("recording what another tab recorded says so and offers no Undo", async () => {
    const rows = named("A", "B");
    const server = await open({ rows });
    server.decided.set(rows[0]?.posting_id ?? 0, "applied");
    await press("a");
    expect(screen.getByText("Already recorded for A Co. Nothing changed.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    await press("z");
    expect(server.writes).toHaveLength(1);
  });
});

describe("applying", () => {
  it("opens the form, records nothing, and only then asks what came of it", async () => {
    const server = await open({ rows: named("A", "B") });
    expect(screen.queryByRole("button", { name: "I applied" })).toBeNull();
    fireEvent.click(button("Apply"));
    await pass(700);
    expect(openTab).toHaveBeenCalled();
    expect(server.writes).toEqual([]);
    expect(title()).toBe("A job");
    fireEvent.click(button("Not yet"));
    await pass(1);
    expect(button("Apply")).toBeTruthy();
    await press("o");
    // Still asked after a look at another job.
    await press("j");
    expect(button("Apply")).toBeTruthy();
    await press("k");
    fireEvent.click(button("I applied"));
    await pass(700);
    expect(server.writes.map((write) => write.split(" ")[0])).toEqual(["apply"]);
    expect(title()).toBe("B job");
  });

  it.each(["javascript:alert(1)", null])("opens nothing for the link %s and says so", async (url) => {
    await open({ rows: [queueRow({ apply_url: url })] });
    await press("o");
    expect(openTab).not.toHaveBeenCalled();
    expect(screen.getByText("This job has no link to a form")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "I applied" })).toBeNull();
  });

  it("copies an answer by its key, only while applying, and never a question's warning", async () => {
    const copied: string[] = [];
    vi.stubGlobal("navigator", { clipboard: { writeText: (text: string) => { copied.push(text); return Promise.resolve(); } } });
    vi.mocked(client.getAnswers).mockResolvedValue({
      identity: { full_name: "Test Person", phone: null }, work_auth: {}, education: [],
      questions: [{ q: "Why us?", a: "Because.", note: "Rewrite this each time" }],
    });
    await open({ rows: named("A") });
    await press("1");
    expect(copied).toEqual([]);
    await press("o");
    await press("1");
    await press("2");
    await press("3");
    expect(copied).toEqual(["Test Person", "Because."]);
    expect(screen.getByText("Rewrite this each time")).toBeTruthy();
    expect(screen.getByText("Not in your saved answers: Phone")).toBeTruthy();
    vi.unstubAllGlobals();
  });
});

describe("the lists kept apart", () => {
  const senior = (name: string) => queueRow({ title: name, review_reason: "seniority_judged_above_band" });

  it("never mix with the jobs to apply to, open from More, and lead back to the same session", async () => {
    await open({ rows: named("A"), review: [senior("Principal"), queueRow({ title: "Held", review_reason: "unevaluated" })] });
    expect(left()).toBe("1 left");
    await press("f");
    fireEvent.click(button("Newest first"));
    await press("Escape");
    fireEvent.click(screen.getByRole("link", { name: /Senior roles\s*1/, hidden: true }));
    await pass(1);
    expect(title()).toBe("Principal");
    expect(left()).toBe("1 left");
    fireEvent.click(screen.getByRole("link", { name: /Set aside\s*1/, hidden: true }));
    await pass(1);
    expect(title()).toBe("Held");
    expect(screen.getByText("Not evaluated yet.")).toBeTruthy();
    fireEvent.click(button("Back to the jobs to apply to"));
    await pass(1);
    expect(title()).toBe("A job");
    expect(button("newest first")).toBeTruthy();
  });

  it("an opened list is shown from the filters or the full list too", async () => {
    await open({ rows: named("A"), review: [senior("Principal")] });
    await press("f");
    fireEvent.click(screen.getByRole("link", { name: /Senior roles\s*1/, hidden: true }));
    await pass(1);
    expect(title()).toBe("Principal");
  });

  it("a job that is not above the level moves over, and Undo moves it back", async () => {
    const row = senior("Principal");
    vi.mocked(client.markNotSenior).mockResolvedValue({ outcome: "created", job_id: row.job_id } as never);
    vi.mocked(client.unmarkNotSenior).mockResolvedValue({ outcome: "created", job_id: row.job_id } as never);
    await open({ rows: [], review: [row] });
    fireEvent.click(screen.getByRole("link", { name: /Senior roles\s*1/, hidden: true }));
    await pass(1);
    fireEvent.click(within(screen.getByRole("group", { name: "What to do with this job" })).getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Not above my level" }));
    await pass(700);
    expect(client.markNotSenior).toHaveBeenCalledWith(row.posting_id);
    await press("z");
    expect(client.unmarkNotSenior).toHaveBeenCalledWith(row.posting_id);
  });
});

describe("a job from another page's link", () => {
  it("is shown, said to be outside the session, and deciding on it leads into the session", async () => {
    const held = queueRow({ title: "Held", review_reason: "unevaluated" });
    window.location.hash = `#/queue?lead=${String(held.posting_id)}`;
    const server = await open({ rows: named("A", "B"), review: [held] });
    expect(title()).toBe("Held");
    expect(screen.getByText(/outside your session/)).toBeTruthy();
    await press("s");
    expect(server.decided.get(held.posting_id)).toBe("skipped");
    expect(title()).toBe("A job");
    expect(left()).toBe("2 left");
  });

  it("a run's address holds that run's jobs only, until it is let go", async () => {
    window.location.hash = "#/queue?run=5";
    await open({ rows: [queueRow({ title: "Old", delivered_run_id: 4 }), queueRow({ title: "New", delivered_run_id: 5 })] });
    expect(title()).toBe("New");
    expect(left()).toBe("1 left");
    fireEvent.click(button("Every run"));
    await pass(1);
    expect(left()).toBe("2 left");
  });

  it("forgets a job the lists do not hold", async () => {
    window.location.hash = "#/queue?lead=999999";
    await open({ rows: named("A") });
    expect(title()).toBe("A job");
    expect(window.location.hash).not.toContain("999999");
  });
});

describe("several at once", () => {
  const all = async () => {
    fireEvent.click(button("See all"));
    await pass(1);
  };
  const pick = (name: string, init: MouseEventInit = {}) => {
    fireEvent.click(screen.getByRole("checkbox", { name: new RegExp(`^Pick ${name} job`) }), init);
  };

  it("skips the picked ones in one write, and one Undo takes back exactly what was written", async () => {
    const rows = named("A", "B", "C", "D", "E");
    const server = await open({ rows });
    await all();
    pick("B");
    pick("D", { shiftKey: true });
    expect(screen.getByRole("group", { name: "Picked jobs" }).textContent).toContain("3 jobs picked");
    server.decided.set(rows[2]?.posting_id ?? 0, "applied"); // decided in another window
    fireEvent.click(button("Skip 3 jobs"));
    await pass(700);
    const ids = [rows[1]?.job_id, rows[3]?.job_id].join();
    expect(server.writes).toHaveLength(1);
    expect(screen.getByText(/Skipped 2 jobs\. 1 job already decided elsewhere: C job\./)).toBeTruthy();
    expect(screen.queryByRole("group", { name: "Picked jobs" })).toBeNull();
    await press("z");
    expect(server.writes[1]).toBe(`unskipMany ${ids}`);
    await pass(700);
    expect(screen.getAllByRole("checkbox")).toHaveLength(4);
  });

  it("Undo brings back the jobs the server gave back, and names the one it did not", async () => {
    const rows = named("A", "B", "C", "D");
    const server = await open({ rows });
    await all();
    pick("B");
    pick("D", { shiftKey: true });
    fireEvent.click(button("Skip 3 jobs"));
    await pass(700);
    server.decided.set(rows[2]?.posting_id ?? 0, "applied"); // applied to in another window since
    await press("z");
    await pass(700);
    expect(screen.getByText("Could not bring back 1 job, decided elsewhere or closed since: C job.")).toBeTruthy();
    const names = screen.getAllByRole("checkbox").map((box) => box.getAttribute("aria-label"));
    expect(names.map((name) => name?.slice(0, 10))).toEqual(["Pick A job", "Pick B job", "Pick D job"]);
  });

  it("moves jobs to Apply by hand and back, and leaves out one already there", async () => {
    const [mine] = named("Mine");
    const rows = named("A", "B");
    const server = await open({ rows, manual: [mine as QueueRow] });
    await all();
    pick("A");
    pick("Mine");
    fireEvent.click(button("Move to Apply by hand"));
    await pass(700);
    expect(server.writes).toEqual([`manualMany ${String(rows[0]?.job_id)}`]);
    pick("A");
    pick("Mine");
    expect(button("Move out of Apply by hand")).toBeTruthy();
  });

  it("puts every job back when the write fails, and Escape lets go of the picks only", async () => {
    const server = await open({ rows: named("A", "B", "C") });
    server.refuse = () => true;
    await all();
    pick("A");
    pick("B");
    fireEvent.click(button("Skip 2 jobs"));
    await pass(700);
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    pick("A");
    screen.getByRole("checkbox", { name: /^Pick A job/ }).focus();
    await press("Escape");
    expect(screen.queryByRole("group", { name: "Picked jobs" })).toBeNull();
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    await press("Escape");
    expect(left()).toBe("3 left");
    expect(button("Skip")).toBeTruthy();
  });

  it("skips every job of a company from the job's own menu", async () => {
    const rows = ["One", "Two"].map((name) => queueRow({ title: name, company: "Same Co" }));
    const server = await open({ rows: [...rows, ...named("A")] });
    fireEvent.click(within(screen.getByRole("group", { name: "What to do with this job" })).getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Skip all 2 at Same Co" }));
    await pass(700);
    expect(server.writes).toEqual([`skipMany ${rows.map((row) => String(row.job_id)).join()}`]);
    expect(title()).toBe("A job");
  });
});

describe("follow-ups", () => {
  it("pins a date a week on, shows it, and Undo clears it", async () => {
    vi.mocked(client.setFollowUp).mockResolvedValue({ outcome: "created", job_id: 1, follow_up: "2026-12-28" } as never);
    vi.mocked(client.clearFollowUp).mockResolvedValue({ outcome: "created", job_id: 1, follow_up: null } as never);
    const rows = named("A");
    await open({ rows });
    fireEvent.click(within(screen.getByRole("group", { name: "What to do with this job" })).getByRole("button", { name: "More" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Follow up in 7 days" }));
    await pass(700);
    expect(client.setFollowUp).toHaveBeenCalledWith(rows[0]?.posting_id, "2026-12-28");
    expect(screen.getByText("Follow up on Dec 28, 2026")).toBeTruthy();
    await press("z");
    expect(client.clearFollowUp).toHaveBeenCalledWith(rows[0]?.posting_id);
    expect(screen.queryByText("Follow up on Dec 28, 2026")).toBeNull();
  });
});

describe("what can go wrong around it", () => {
  it("a server older than the page still gives every job", async () => {
    const bare = withoutFields(queueRow({ title: "Old wire" }), ["pay", "staffing", "checks", "sponsor_seen", "judge_verdict", "follow_up", "freshness"]);
    vi.mocked(client.getQueue).mockResolvedValue({ rows: [bare], counts: {} } as never);
    vi.mocked(client.getDetail).mockResolvedValue({ row: bare, jd_body: "Text.", requirements: [], board_target: null });
    render(<App />);
    await start();
    expect(title()).toBe("Old wire");
    await press("f");
    // Nothing here says anything of visas, so the sentence does not ask about them.
    expect(document.querySelector("[data-slot=spon]")).toBeNull();
  });

  it("a load that fails says why and can be tried again", async () => {
    vi.mocked(client.getQueue).mockRejectedValueOnce(new Error("The store is busy."));
    render(<App />);
    await start();
    expect(screen.getByRole("alert").textContent).toContain("The store is busy.");
    serveJobs(client, { rows: named("A") });
    fireEvent.click(button("Try again"));
    await start();
    expect(title()).toBe("A job");
  });

  it("a job whose text cannot be read keeps its facts and its buttons, and can be tried again", async () => {
    const rows = named("A", "B");
    serveJobs(client, { rows });
    vi.mocked(client.getDetail).mockRejectedValueOnce(new Error("No answer."));
    render(<App />);
    await start();
    expect(screen.getByRole("alert").textContent).toContain("No answer.");
    expect(button("Skip")).toBeTruthy();
    fireEvent.click(button("Try again"));
    await pass(200);
    expect(screen.getAllByText("Text of A job.").length).toBeGreaterThan(0);
  });

  it("a job that cannot be drawn leaves the way to the next one", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const rows = named("A", "B");
    serveJobs(client, { rows });
    const drawn = vi.mocked(client.getDetail).getMockImplementation();
    vi.mocked(client.getDetail).mockImplementation((id) =>
      id === rows[0]?.posting_id ? Promise.resolve({ row: rows[0], jd_body: "x", requirements: undefined, board_target: null } as never) : (drawn as typeof client.getDetail)(id),
    );
    render(<App />);
    await start();
    expect(screen.getByText("This job could not be drawn.")).toBeTruthy();
    await press("j");
    expect(title()).toBe("B job");
  });

  it("asks for the text of the job it stops on, not of every job passed", async () => {
    await open({ rows: named("A", "B", "C", "D", "E", "F") });
    vi.mocked(client.getDetail).mockClear();
    for (let i = 0; i < 4; i += 1) {
      key("j", { repeat: true });
      await pass(20);
    }
    await pass(300);
    expect(title()).toBe("E job");
    // E, where it stopped, and F, which is next.
    expect(vi.mocked(client.getDetail).mock.calls).toHaveLength(2);
  });
});

describe("what is on screen", () => {
  it("hides a part for this window size only, and remembers it", async () => {
    await open({ rows: named("A", "B") });
    expect(screen.queryByRole("complementary", { name: "Up next" })).toBeNull(); // half a window starts without it
    const toggle = (name: string) => screen.getByRole("switch", { name, hidden: true });
    fireEvent.click(toggle("Skills"));
    fireEvent.click(toggle("Up next"));
    expect(screen.queryByRole("heading", { name: /Skills it names/ })).toBeNull();
    expect(screen.getByRole("complementary", { name: "Up next" })).toBeTruthy();
    window.innerWidth = 2560;
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByRole("heading", { name: /Skills it names/ })).toBeTruthy();
    expect(JSON.parse(localStorage.getItem("boardwatch.jobs.parts") ?? "")).toMatchObject({ half: { skills: false, next: true }, full: { skills: true } });
    window.innerWidth = 1024;
  });

  it("saves a session by what it says, and deletes it with one Undo", async () => {
    await open({ rows: named("A", "B") });
    await press("f");
    const quick = () => within(document.querySelector(".saved") as HTMLElement).getByRole("button", { name: "Newest first" });
    const kept = () => within(document.querySelectorAll<HTMLElement>(".saved")[1] as HTMLElement).getByRole("button", { name: "newest first" });
    fireEvent.click(quick());
    fireEvent.click(button("Save this session"));
    fireEvent.click(button("Save this session"));
    expect(screen.getByText("You already saved this session")).toBeTruthy();
    fireEvent.click(button("Clear all"));
    fireEvent.click(kept());
    expect(quick().getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(button("Delete newest first"));
    expect(screen.queryByRole("button", { name: "Delete newest first" })).toBeNull();
    await press("z");
    expect(button("Delete newest first")).toBeTruthy();
  });

  it("works in a browser that will not store anything", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("off"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("off"); });
    const server = await open({ rows: named("A", "B") });
    await press("s");
    expect(server.writes).toHaveLength(1);
    expect(title()).toBe("B job");
    await press("f");
    fireEvent.click(button("Save this session"));
    expect(screen.getByText(/would not store the session/)).toBeTruthy();
  });
});
