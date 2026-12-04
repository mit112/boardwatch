import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { SentCheck } from "../api/types";

/*
 * T386: the History panel's "what was sent" block, one test per state the server can report. The
 * server decides every state (it hashes the files); these tests pin what the page says for each,
 * and that "Open the sent PDF" is offered only when the copy matches, never in place of a missing
 * or changed one.
 */

vi.mock("../api/client", () => ({
  FIXTURE_MODE: false,
  getApplicationSent: vi.fn(),
  openPdf: vi.fn(),
  openSentPdf: vi.fn(),
}));

import { getApplicationSent, openPdf, openSentPdf } from "../api/client";
import { SentRecord, sentLine } from "../components/SentRecord";

const SHA = "0123456789abcdef".repeat(4);

function check(overrides: Partial<SentCheck>): SentCheck {
  return {
    sent: {
      pdf_sha256: SHA,
      pdf_missing_reason: null,
      persona: "backend",
      posting_version_id: 812,
      queue_folder: "_applied/acme-backend",
    },
    posting_id: 41,
    copy: "match",
    current: "same",
    jd_changed: false,
    ...overrides,
  };
}

async function renderWith(response: SentCheck, onError = vi.fn()) {
  vi.mocked(getApplicationSent).mockResolvedValue(response);
  vi.mocked(openPdf).mockResolvedValue();
  vi.mocked(openSentPdf).mockResolvedValue();
  render(<SentRecord applicationId={7} revision={null} onError={onError} />);
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

const sentButton = () => screen.queryByRole("button", { name: "Open the sent PDF" });
const currentButton = () => screen.queryByRole("button", { name: "Open the current PDF" });

afterEach(() => {
  vi.clearAllMocks();
});

describe("SentRecord", () => {
  it("names the résumé, persona and JD version, with the full hash", async () => {
    await renderWith(check({}));
    expect(screen.getByText("Sent: résumé 01234567, persona backend, JD version 812")).toBeTruthy();
    expect(screen.getByText(`SHA-256 ${SHA}`)).toBeTruthy();
    expect(vi.mocked(getApplicationSent)).toHaveBeenCalledWith(7);
  });

  it("matching copy: says so and opens the sent copy, not the current file", async () => {
    await renderWith(check({}));
    expect(screen.getByText("The _applied/ copy holds the bytes you sent.")).toBeTruthy();
    expect(screen.getByText("The résumé on file now is the one you sent.")).toBeTruthy();
    expect(currentButton()).toBeNull();
    fireEvent.click(sentButton() as HTMLElement);
    expect(vi.mocked(openSentPdf)).toHaveBeenCalledWith(7);
    expect(vi.mocked(openPdf)).not.toHaveBeenCalled();
  });

  it("re-tailored: warns and offers both files", async () => {
    await renderWith(check({ current: "differs" }));
    expect(screen.getByText("The résumé on file now differs from the one you sent.")).toBeTruthy();
    fireEvent.click(sentButton() as HTMLElement);
    fireEvent.click(currentButton() as HTMLElement);
    expect(vi.mocked(openSentPdf)).toHaveBeenCalledWith(7);
    expect(vi.mocked(openPdf)).toHaveBeenCalledWith(41);
  });

  it("copy missing: says so and offers no sent PDF", async () => {
    await renderWith(check({ copy: "missing" }));
    expect(
      screen.getByText(
        "The sent copy is missing or changed: there is no _applied/ copy where it was filed.",
      ),
    ).toBeTruthy();
    expect(sentButton()).toBeNull();
    expect(currentButton()).toBeNull();
  });

  it("copy altered: says so and never offers the current file in its place", async () => {
    // The canonical file still matches, so a page that fell back to it would have something to
    // open. It must not: the sent copy is the only thing "Open the sent PDF" may mean.
    await renderWith(check({ copy: "altered", current: "same" }));
    expect(
      screen.getByText(
        "The sent copy is missing or changed: the _applied/ copy's bytes no longer match the ones you sent.",
      ),
    ).toBeTruthy();
    expect(sentButton()).toBeNull();
    expect(currentButton()).toBeNull();
  });

  it("copy altered on a re-tailored lead: the current file is offered only as the current one", async () => {
    await renderWith(check({ copy: "altered", current: "differs" }));
    expect(sentButton()).toBeNull();
    fireEvent.click(currentButton() as HTMLElement);
    expect(vi.mocked(openPdf)).toHaveBeenCalledWith(41);
    expect(vi.mocked(openSentPdf)).not.toHaveBeenCalled();
  });

  it("an absent record is said as absent, never as nothing sent", async () => {
    await renderWith({ sent: null, posting_id: null, copy: null, current: null, jd_changed: null });
    expect(screen.getByText(/^No record of what was sent\./)).toBeTruthy();
    expect(sentButton()).toBeNull();
  });

  it("a PDF unread at mark time names the recorded reason", async () => {
    await renderWith(
      check({
        sent: { ...check({}).sent!, pdf_sha256: null, pdf_missing_reason: "missing_file" },
        copy: "unverifiable",
        current: "unverifiable",
      }),
    );
    expect(screen.getByText(/could not be read when this was marked applied \(missing_file\)/)).toBeTruthy();
    expect(screen.getByText("Sent: résumé not read, persona backend, JD version 812")).toBeTruthy();
    expect(sentButton()).toBeNull();
  });

  it("a JD changed after applying points at JD changes rather than repeating it", async () => {
    const target = document.createElement("section");
    target.id = "jd-changes";
    target.tabIndex = -1;
    const scroll = vi.fn();
    target.scrollIntoView = scroll;
    document.body.appendChild(target);
    await renderWith(check({ jd_changed: true }));
    expect(screen.getByText("The JD changed after you applied.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "See what changed in JD changes" }));
    expect(scroll).toHaveBeenCalled();
    expect(document.activeElement).toBe(target);
    target.remove();
  });

  it("a failed open is reported, not swallowed", async () => {
    const onError = vi.fn();
    await renderWith(check({}), onError);
    vi.mocked(openSentPdf).mockRejectedValueOnce(new Error("could not fetch the sent copy"));
    fireEvent.click(sentButton() as HTMLElement);
    await act(async () => {
      await Promise.resolve();
    });
    expect(onError).toHaveBeenCalledWith("could not fetch the sent copy");
  });
});

describe("sentLine", () => {
  it("names every unknown as unknown", () => {
    expect(sentLine({ pdf_sha256: null, persona: null, posting_version_id: null })).toBe(
      "Sent: résumé not read, persona unknown, JD version unknown",
    );
  });
});
