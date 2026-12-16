import { useEffect, useRef, useState } from "react";

import { getApplicationSent, openPdf, openSentPdf } from "../api/client";
import type { SentCheck, SentSummary } from "../api/types";
import type { Mark } from "../lib/jobStatus";
import { StatusMark } from "./StatusMark";

/*
 * T386: what was sent with an application, and whether the files on disk still hold it.
 *
 * The server compares the hash T385 recorded at mark time with two files read now: the `_applied/`
 * copy, and the current PDF the row's "Open PDF" serves. The page only reports its answer. "Open
 * the sent PDF" is offered only when the copy matches, because the server sends the copy only
 * then; a missing or changed copy is said in words, and the current file is never offered in its
 * place under the sent copy's name.
 */

/** The section `JdChanges` renders; the JD's own diff lives there and is not repeated here. */
export const JD_CHANGES_ID = "jd-changes";

/** "Sent: résumé 1a2b3c4d, persona backend, JD version 812". Each unknown is named as unknown. */
export function sentLine(sent: SentSummary): string {
  const resume = sent.pdf_sha256 === null ? "résumé not read" : `résumé ${sent.pdf_sha256.slice(0, 8)}`;
  const persona = sent.persona === null ? "persona unknown" : `persona ${sent.persona}`;
  const version =
    sent.posting_version_id === null
      ? "JD version unknown"
      : `JD version ${String(sent.posting_version_id)}`;
  return `Sent: ${resume}, ${persona}, ${version}`;
}

/** The copy's state as a mark. `reason` is T385's `pdf_missing_reason`, shown when nothing could be
 *  hashed at mark time. */
function copyMark(copy: NonNullable<SentCheck["copy"]>, reason: string | null): Mark {
  switch (copy) {
    case "match":
      return { tone: "ok", label: "The _applied/ copy holds the bytes you sent." };
    case "altered":
      return {
        tone: "unknown",
        label:
          "The sent copy is missing or changed: the _applied/ copy's bytes no longer match the ones you sent.",
      };
    case "missing":
      return {
        tone: "unknown",
        label:
          "The sent copy is missing or changed: there is no _applied/ copy where it was filed.",
      };
    case "not_filed":
      return {
        tone: "quiet",
        label: "No _applied/ copy was filed for this application, so there is no sent copy to open.",
      };
    case "unverifiable":
      return {
        tone: "quiet",
        label: `The PDF could not be read when this was marked applied (${reason ?? "no reason recorded"}), so there is nothing to compare.`,
      };
  }
}

function currentMark(current: NonNullable<SentCheck["current"]>): Mark | null {
  switch (current) {
    case "same":
      return { tone: "ok", label: "The résumé on file now is the one you sent." };
    case "differs":
      return { tone: "unknown", label: "The résumé on file now differs from the one you sent." };
    case "missing":
      return { tone: "quiet", label: "No résumé is on file for this posting now." };
    case "unverifiable":
      // The copy's line already says nothing was hashed at mark time.
      return null;
  }
}

const BUTTON =
  "inline-flex min-h-8 items-center rounded-sm border border-control px-3 text-sm text-fg-2 transition-colors duration-150 ease-in-out hover:border-fg-2 hover:text-fg";

export function SentRecord({
  applicationId,
  revision,
  onError,
  showLine = true,
  onShowChanges,
}: {
  applicationId: number;
  /** The row's `last_activity_at`: a status change can add a new record, so it re-reads. */
  revision: string | null;
  onError: (message: string) => void;
  /** False where the page already shows the sent line beside this block. */
  showLine?: boolean;
  /** Where the JD changes are not on screen yet: the page brings them up, then scrolls to them. */
  onShowChanges?: () => void;
}) {
  const [check, setCheck] = useState<SentCheck | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  /* Only the newest read may land, as in `ApplicationHistory`. */
  const latest = useRef(0);

  useEffect(() => {
    const ticket = ++latest.current;
    void Promise.resolve()
      .then(() => getApplicationSent(applicationId))
      .then((response) => {
        if (ticket !== latest.current) return;
        setCheck(response);
        setFailed(null);
      })
      .catch((caught: unknown) => {
        if (ticket !== latest.current) return;
        setFailed(caught instanceof Error ? caught.message : "unknown error");
      });
  }, [applicationId, revision]);

  const open = (opening: Promise<void>, fallback: string) => {
    void opening.catch((caught: unknown) => {
      onError(caught instanceof Error ? caught.message : fallback);
    });
  };

  if (failed !== null) {
    return <p className="text-sm text-fg-2">Could not check what was sent: {failed}</p>;
  }
  // `== null`: a client mock that answers nothing reads as still loading, never as a crash.
  if (check == null) {
    return (
      <p role="status" className="text-sm text-fg-2">
        Checking what was sent…
      </p>
    );
  }
  const { sent } = check;
  if (sent === null || check.copy === null) {
    return (
      <p className="text-sm text-fg-2">
        No record of what was sent. Imported applications, and ones marked before boardwatch kept
        this record, have none.
      </p>
    );
  }
  const current = check.current === null ? null : currentMark(check.current);
  const postingId = check.posting_id;
  return (
    <div
      {...(showLine ? { role: "region", "aria-label": "What was sent" } : {})}
      className="flex flex-col gap-1.5"
    >
      {showLine ? <p className="text-sm text-fg">{sentLine(sent)}</p> : null}
      {sent.pdf_sha256 === null ? null : (
        <p className="font-mono text-xs break-all text-fg-3">SHA-256 {sent.pdf_sha256}</p>
      )}
      <StatusMark size="md" mark={copyMark(check.copy, sent.pdf_missing_reason)} />
      {current === null ? null : <StatusMark size="md" mark={current} />}
      {check.jd_changed === true ? (
        <span className="flex flex-wrap items-center gap-x-2">
          <StatusMark size="md" mark={{ tone: "unknown", label: "The JD changed after you applied." }} />
          <button
            type="button"
            onClick={() => {
              if (onShowChanges !== undefined) {
                onShowChanges();
                return;
              }
              const section = document.getElementById(JD_CHANGES_ID);
              section?.scrollIntoView({ block: "start" });
              section?.focus({ preventScroll: true });
            }}
            className="rounded-sm text-sm text-accent underline underline-offset-2"
          >
            See what changed in JD changes
          </button>
        </span>
      ) : null}
      {check.copy === "match" || (check.current === "differs" && postingId !== null) ? (
        <span className="flex flex-wrap items-center gap-2">
          {check.copy === "match" ? (
            <button
              type="button"
              title="Opens the _applied/ copy, inline, in a new tab."
              onClick={() => {
                open(openSentPdf(applicationId), "Could not open the sent PDF.");
              }}
              className={BUTTON}
            >
              Open the sent PDF
            </button>
          ) : null}
          {check.current === "differs" && postingId !== null ? (
            <button
              type="button"
              title="Opens the résumé on file now, which is not the one you sent."
              onClick={() => {
                open(openPdf(postingId), "Could not open the current PDF.");
              }}
              className={BUTTON}
            >
              Open the current PDF
            </button>
          ) : null}
        </span>
      ) : null}
    </div>
  );
}
