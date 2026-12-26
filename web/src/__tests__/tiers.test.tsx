import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { QueueRow, TierReason } from "../api/types";
import { serveJobs, type Lane } from "../test/jobsServer";
import { appliedResponse, queueRow } from "../test/rows";

/*
 * The tiers on the Jobs screen. The server decides them (`tests/unit/test_job_tiers.py`); here is what
 * the reader sees of them, and which jobs come up when they are asked for.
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

const tier = (title: string, name: "gold" | "silver" | "bronze" | "staffing", reason: TierReason, more: Partial<QueueRow> = {}): QueueRow =>
  queueRow({ title, company: `${title} Co`, job_tier: { tier: name, reason }, ...more });
/** In the server's order: the gold job is not first there. */
const LIST = (): QueueRow[] => [
  tier("Older gold", "silver", "new_grad_top_older"),
  tier("Big no level", "silver", "top_no_level"),
  tier("Unread", "bronze", "not_judged"),
  tier("The gold one", "gold", "new_grad_top"),
  tier("Agency", "staffing", "staffing", { staffing: true }),
  queueRow({ title: "Sent by the tool", company: "Tool Co", apply_route: "auto" }),
];

async function pass(ms = 20): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}
async function open(lanes: Partial<Record<Lane, QueueRow[]>>) {
  const server = serveJobs(client, lanes);
  render(<App />);
  for (let i = 0; i < 3; i += 1) await pass();
  return server;
}
const press = async (key: string): Promise<void> => {
  fireEvent.keyDown(document.activeElement ?? document.body, { key });
  await pass(700);
};
const click = async (name: string | RegExp, role = "button"): Promise<void> => {
  fireEvent.click(screen.getByRole(role, { name }));
  await pass(700);
};
const slot = (name: string): void => {
  fireEvent.click(document.querySelector(`[data-slot=${name}]`) as HTMLElement);
};
/** The titles of the session, from "See all". */
async function listed(): Promise<string[]> {
  await click("See all");
  const titles = [...document.querySelectorAll(".every .who b")].map((title) => title.textContent);
  await click("One at a time");
  return titles;
}

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-21T15:00:00") });
  window.location.hash = "#/queue";
  vi.mocked(client.getApplied).mockResolvedValue(appliedResponse([]));
  vi.mocked(client.getAnswers).mockResolvedValue({ identity: {}, work_auth: {}, education: [], questions: [] });
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  window.location.hash = "";
});

it("gold comes first, then a top employer's job that asks for a year, and the rest keep the server's order", async () => {
  await open({ rows: [...LIST(), tier("One year", "silver", "top_a_year")] });
  expect(await listed()).toEqual(["The gold one", "One year", "Older gold", "Big no level", "Unread", "Agency", "Sent by the tool"]);
});

it("a job says its tier and why in words, and a job with none says nothing", async () => {
  await open({ rows: LIST() });
  const job = screen.getByRole("article", { name: "Job" });
  expect(within(job).getByText("Gold")).toBeTruthy();
  expect(job.textContent).toContain("New-grad job at a top employer, and new");
  await press("j");
  expect(job.textContent).toContain("New-grad job at a top employer, more than 2 weeks old");
  for (let i = 0; i < 4; i += 1) await press("j");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Sent by the tool");
  expect(job.querySelector("[data-tier]")).toBeNull();
});

describe("the tier filter", () => {
  const choose = async (name: RegExp) => {
    await press("f");
    slot("tier");
    await click(name);
  };

  it("holds exactly the jobs of the tier, and staffing is in none of the other three", async () => {
    await open({ rows: LIST() });
    await choose(/^Silver\d/);
    await press("Escape");
    expect(await listed()).toEqual(["Older gold", "Big no level"]);
    await press("f");
    await click("Bronze");
    await click("Gold");
    await press("Escape");
    expect((await listed()).sort()).toEqual(["Big no level", "Older gold", "The gold one", "Unread"]);
  });

  it("a reason narrows its own tier and leaves the other tiers whole", async () => {
    await open({ rows: LIST() });
    await choose(/^Silver\d/);
    await click(/^Gold\d/);
    await click(/^Gold, but older than 2 weeks/);
    await press("Escape");
    expect(await listed()).toEqual(["The gold one", "Older gold"]);
    // Letting the tier go lets its reason go: silver chosen again is all of silver.
    await press("f");
    await click("Silver");
    await click("Silver");
    await click("Gold");
    await press("Escape");
    expect(await listed()).toEqual(["Older gold", "Big no level"]);
  });

  it("mixes with the other filters, and Not leaves a tier out", async () => {
    await open({ rows: LIST() });
    await press("f");
    slot("tier");
    await click("Not Staffing");
    slot("words");
    fireEvent.change(screen.getByRole("textbox", { name: "Words in the title" }), { target: { value: "agency, gold" } });
    await press("Escape");
    await press("Escape");
    expect(await listed()).toEqual(["The gold one", "Older gold"]);
  });

  it("says how many jobs it left out for having no tier", async () => {
    await open({ rows: LIST() });
    await choose(/^Gold\d/);
    expect(document.querySelector("[data-blind=tier]")?.textContent).toContain(
      "1 job left out because only jobs to apply to by hand have a tier",
    );
  });

  it("is not offered when no job has a tier", async () => {
    await open({ rows: [queueRow({ title: "Plain" })] });
    expect(document.querySelector(".gold")).toBeNull();
    await press("f");
    expect(document.querySelector("[data-slot=tier]")).toBeNull();
  });
});

describe("Gold in the header", () => {
  it("counts the gold jobs, a repeat once, and opens them; the way back brings the old session", async () => {
    const rows = [...LIST(), tier("Twin", "gold", "new_grad_top"), tier("Twin", "gold", "new_grad_top")];
    await open({ rows });
    await press("f");
    slot("tier");
    await click(/^Bronze\d/);
    await press("Escape");
    expect(await listed()).toEqual(["Unread"]);
    await click(/^Gold 2$/, "link");
    expect(await listed()).toEqual(["The gold one", "Twin"]);
    await click("Back to your session");
    expect(await listed()).toEqual(["Unread"]);
  });

  it("then a list kept apart, still comes back to the session the reader made", async () => {
    await open({ rows: LIST(), review: [queueRow({ title: "Chief", review_reason: "seniority_above_band" })] });
    await press("f");
    await click("Bronze");
    await press("Escape");
    await click(/^Gold 1$/, "link");
    // Behind the closed More menu, which this test's browser cannot open.
    fireEvent.click(screen.getByRole("link", { name: /^Senior roles/, hidden: true }));
    await pass(700);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Chief");
    await click("Back to the jobs to apply to");
    expect(await listed()).toEqual(["Unread"]);
  });

  it("counts down as they are decided, and goes when none is left", async () => {
    await open({ rows: LIST() });
    expect(screen.getByRole("link", { name: "Gold 1" })).toBeTruthy();
    await press("s");
    expect(screen.queryByRole("link", { name: /^Gold/ })).toBeNull();
  });
});

it("a tier or a reason only a newer server knows breaks nothing", async () => {
  await open({
    rows: [
      queueRow({ title: "New tier", job_tier: { tier: "platinum", reason: "new_grad_top" } as unknown as NonNullable<QueueRow["job_tier"]> }),
      queueRow({ title: "New reason", job_tier: { tier: "silver", reason: "moon" } as unknown as NonNullable<QueueRow["job_tier"]> }),
    ],
  });
  expect(document.querySelector(".hero [data-tier]")).toBeNull();
  await press("j");
  expect(document.querySelector(".hero .tier")?.textContent.trim()).toBe("Silver");
  await press("f");
  slot("tier");
  await press("Escape");
  expect(await listed()).toEqual(["New tier", "New reason"]);
});

it("a tier this page does not know from storage is dropped, not kept as a filter nobody can see", async () => {
  localStorage.setItem("boardwatch.jobs.session", JSON.stringify({ tier: { platinum: 1 }, tierWhy: { luck: 1 } }));
  await open({ rows: LIST() });
  expect((await listed()).length).toBe(6);
});

describe("the kind of work", () => {
  const rows = (): QueueRow[] => [
    tier("Gold phone", "gold", "new_grad_top", { kinds: ["Mobile"] }),
    tier("Gold cloud", "gold", "new_grad_top", { kinds: ["Cloud and operations", "Data"] }),
    tier("Gold plain", "gold", "new_grad_top", { kinds: [] }),
    tier("Silver phone", "silver", "top_no_level", { kinds: ["Mobile", "AI"] }),
  ];
  const openWork = async () => {
    await press("f");
    slot("work");
  };

  it("filters inside a tier, and a job of two kinds is found by either", async () => {
    await open({ rows: rows() });
    await press("f");
    await click("Gold");
    slot("work");
    await click(/^Mobile1$/);
    await press("Escape");
    expect(document.querySelector(".sess button")?.textContent).toBe("Gold · Mobile work");
    await press("f");
    slot("work");
    await click(/^Mobile1$/);
    await click(/^Data1$/);
    await press("Escape");
    await press("f");
    await click("Gold");
    slot("work");
    await click(/^Data1$/);
    await click(/^AI1$/);
    await press("Escape");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Silver phone");
  });

  it("leaves a title that names no kind out aloud, and puts it in on request", async () => {
    await open({ rows: rows() });
    await openWork();
    await click(/^Mobile2$/);
    const said = document.querySelector("[data-blind=work]");
    expect(said?.textContent).toContain("1 job left out because its title does not say what kind of work it is");
    fireEvent.click(within(said as HTMLElement).getByRole("button", { name: "Include it" }));
    await press("Escape");
    expect((await listed()).sort()).toEqual(["Gold phone", "Gold plain", "Silver phone"]);
  });

  it("Not leaves a kind out and keeps the titles that name none", async () => {
    await open({ rows: rows() });
    await openWork();
    await click("Not Mobile");
    await press("Escape");
    expect((await listed()).sort()).toEqual(["Gold cloud", "Gold plain"]);
  });

  it("is not offered by a server older than the page", async () => {
    const old = queueRow({ title: "Plain" });
    delete old.kinds;
    await open({ rows: [old] });
    await press("f");
    expect(document.querySelector("[data-slot=work]")).toBeNull();
  });
});
