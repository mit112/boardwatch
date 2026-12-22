import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ReviewReason, Verdict } from "../api/types";
import { fromANewerServer, queueResponse, queueRow } from "../test/rows";

/*
 * D-363's containment at the route. One job that cannot be drawn is in `jobsPage.test.tsx`, and the root
 * boundary in `main.tsx` is `rootBoundary.test.tsx` because it has to import that module for real.
 *
 * The claim under test is one sentence: a component that throws while RENDERING costs a CARD, not
 * the page. So every assertion here is paired — the fallback appeared AND the part that was
 * supposed to survive is still on the page. A test that only looked for the fallback would pass
 * just as happily against a blank document with one card in it, which is the failure.
 *
 * Every throw is produced by real component code meeting real data, never by a mocked component
 * rigged to throw. The data is a value of the WRONG SHAPE off the wire — a list that is not a
 * list, a missing list — which is what a server newer or older than the bundle can send, and
 * which no `== null` guard reaches. (A member this bundle has never heard of in a CLOSED catalog
 * used to be the trigger; the status model now degrades those to plain text and does not throw,
 * which the last test pins as its own property.)
 *
 * Boundaries catch render, lifecycle and constructor throws and nothing else. Nothing here throws
 * from an event handler or a promise, because React never sees those and a test that pretended
 * otherwise would be asserting against React rather than against this application.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getQueue: vi.fn(),
  getApplied: vi.fn(() => new Promise(() => undefined)),
  getDetail: vi.fn(() => new Promise(() => undefined)),
  getAnswers: vi.fn(() => new Promise(() => undefined)),
  getRuns: vi.fn(),
  getFunnel: vi.fn(),
  markApplied: vi.fn(),
  markSkipped: vi.fn(),
  unskip: vi.fn(),
  revealFolder: vi.fn(),
  openPdf: vi.fn(),
}));

// Imported AFTER the mock factory, which vitest hoists above both.
import { getQueue } from "../api/client";
import { App } from "../App";

const UNKNOWN_REASON = fromANewerServer<ReviewReason>("held_for_a_reason_this_bundle_lacks");
const UNKNOWN_VERDICT = fromANewerServer<Verdict>("a_verdict_this_bundle_lacks");
/** Something that claims to be a list of two places and is not one, so reading the row's
 *  locations throws. */
const MALFORMED_LOCATIONS = { length: 2 } as unknown as string[];

describe("render containment", () => {
  beforeEach(() => {
    // React reports every caught error through `console.error`, and `ErrorBoundary` logs the
    // component stack on top of that. Silenced so a passing run reads as a passing run.
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  it("keeps the navigation when the whole queue view throws", async () => {
    // Every filter and count reads a row's places, so no boundary inside the page can contain this.
    vi.mocked(getQueue).mockResolvedValue(queueResponse([queueRow({ locations: MALFORMED_LOCATIONS })]));

    render(<App />);

    expect(await screen.findByText("This view could not be drawn.")).toBeTruthy();
    // The header sits outside the boundary, so the other view stays one click away — which is the
    // only way out this card offers the reader.
    expect(screen.getByRole("link", { name: "Jobs" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Runs", hidden: true })).toBeTruthy();
  });

  it("draws a job whose verdict and reason this bundle has never heard of, as plain text", async () => {
    // The OTHER half of the story: a catalog member from a newer server is not an error. It must
    // degrade to a row that says nothing it cannot back up, with no card and no boundary involved.
    const apply = [queueRow({ verdict: UNKNOWN_VERDICT, title: "Unfamiliar Verdict Engineer" })];
    const review = [
      queueRow({ review_reason: UNKNOWN_REASON, title: "Unfamiliar Reason Engineer" }),
    ];
    vi.mocked(getQueue).mockResolvedValue(queueResponse(apply, review));

    render(<App />);
    expect(await screen.findByRole("heading", { level: 1, name: "Unfamiliar Verdict Engineer" })).toBeTruthy();
    // A reason it does not know is still a hold: the job is with those set aside, and it is drawn.
    fireEvent.click(await screen.findByRole("link", { name: /Set aside\s*1/, hidden: true }));
    expect(await screen.findByRole("heading", { level: 1, name: "Unfamiliar Reason Engineer" })).toBeTruthy();
    expect(screen.queryByText(/could not be drawn/)).toBeNull();
  });
});
