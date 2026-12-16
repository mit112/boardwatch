import { useEffect, useId, useImperativeHandle, useRef, useState } from "react";
import type { ReactNode, Ref } from "react";

import { openPdf } from "../../api/client";
import { isShortAnswer, kitAnswerList, kitModel, type KitDetail } from "../../lib/applyKit";
import { parentDirectory, pathFromFileUri } from "../../lib/format";
import type { ApplyKitPanelProps } from "./contracts";

/*
 * Read-and-copy only. Nothing here types into an employer's page.
 *
 * Kept from the old answers panel, on purpose:
 *   - a question's note is SHOWN and never copied (it may warn against reusing the answer);
 *   - a field with no value is not an answer, so it is folded behind one closed line;
 *   - a copy can fail, and then the reader is told, not shown "Copied";
 *   - the path copied for upload is the real file path.
 */

/** Lets the page copy answer number N (keys 1 to 9) through the same path a click takes. */
export interface ApplyKitHandle {
  /** 1-based. Does nothing when there is no such answer. */
  copyNth: (n: number) => void;
}

const FLASH_MS = 1200;
/** A value longer than this takes the row to itself instead of being cut. */
const WIDE_VALUE = 32;

const quiet =
  "rounded-sm text-fg-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";
const small =
  "inline-flex min-h-8 items-center rounded-sm border border-control px-3 text-sm text-fg-2 hover:border-fg-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section
      aria-label={title}
      className="border-b border-frame p-6 last:border-b-0"
    >
      <h3 className="mb-3 text-sm font-semibold text-fg">{title}</h3>
      {children}
    </section>
  );
}

/** One saved answer: its name over its value, and the whole cell copies it. */
function Detail({
  detail,
  nth,
  copied,
  onCopy,
}: {
  detail: KitDetail;
  /** The number key that copies it, or null. */
  nth: number | null;
  copied: boolean;
  onCopy: (id: string, label: string, value: string) => void;
}) {
  return (
    <button
      type="button"
      aria-label={`Copy ${detail.label}: ${detail.value}`}
      title={nth === null ? detail.value : `${detail.value} (key ${String(nth)})`}
      onClick={() => {
        onCopy(detail.id, detail.label, detail.value);
      }}
      className={`${quiet} block min-w-0 py-2 text-left ${detail.value.length > WIDE_VALUE ? "col-span-2" : ""}`}
    >
      <span className="block text-xs text-fg-3">{copied ? "Copied" : detail.label}</span>
      <span className="block truncate text-sm text-fg">{detail.value}</span>
    </button>
  );
}

export function ApplyKitPanel({
  row,
  answers,
  answersError,
  canReveal,
  onReveal,
  onCopied,
  onCopyFailed,
  askSent,
  recording,
  onSent,
  onNotSent,
  ref,
}: ApplyKitPanelProps & { ref?: Ref<ApplyKitHandle> }) {
  const headingId = useId();
  const [flash, setFlash] = useState<string | null>(null);
  const [announce, setAnnounce] = useState("");
  const [previewError, setPreviewError] = useState<string | null>(null);
  const timer = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      if (timer.current !== undefined) window.clearTimeout(timer.current);
    },
    [],
  );

  const copy = (id: string, label: string, value: string) => {
    void (async () => {
      try {
        await navigator.clipboard.writeText(value);
      } catch {
        onCopyFailed();
        return;
      }
      setFlash(id);
      setAnnounce(`Copied ${label}`);
      onCopied(label);
      if (timer.current !== undefined) window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => {
        setFlash(null);
      }, FLASH_MS);
    })();
  };

  // No dependency list: the handle is rebuilt each render, so it always copies what is drawn.
  const list = kitAnswerList(answers);
  useImperativeHandle(ref, () => ({
    copyNth: (n: number) => {
      const entry = list[n - 1];
      if (entry !== undefined && n >= 1 && n <= 9)
        copy(entry.id, entry.label, entry.value);
    },
  }));

  const pdfPath = pathFromFileUri(row.pdf_uri);
  const fileName =
    pdfPath === null ? null : (pdfPath.split(/[/\\]/).pop() ?? pdfPath);
  const folder = parentDirectory(pdfPath);

  const model = answers === null ? null : kitModel(answers);

  return (
    <section
      aria-labelledby={headingId}
      className="max-h-full overflow-auto rounded-md border border-frame bg-surface"
    >
      {/* One status node, always mounted: a live region that appears with its text is missed. */}
      <p role="status" aria-live="polite" className="sr-only">
        {announce}
      </p>

      <h2
        id={headingId}
        className="border-b border-frame px-6 py-4 text-sm font-semibold text-fg"
      >
        Apply kit
      </h2>

      {askSent ? (
        <div className="border-b border-frame p-6">
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-frame p-4">
            <p className="text-sm text-fg">Did you send it?</p>
            <span className="flex items-center gap-2">
              <button
                type="button"
                aria-disabled={recording}
                onClick={() => {
                  if (!recording) onSent();
                }}
                className="inline-flex min-h-8 items-center rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary hover:bg-primary-strong focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
              >
                {recording ? "Recording…" : "Yes, record it"}
              </button>
              <button
                type="button"
                aria-disabled={recording}
                onClick={() => {
                  if (!recording) onNotSent();
                }}
                className={`${small} min-h-8`}
              >
                Not yet
              </button>
            </span>
          </div>
        </div>
      ) : null}

      <Section title="Résumé">
        {pdfPath === null ? (
          <p className="text-sm text-fg-2">No résumé yet</p>
        ) : (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <span
              className="min-w-40 flex-1 truncate text-sm text-fg"
              title={pdfPath}
            >
              {fileName}
            </span>
            <button
              type="button"
              className={small}
              title="Opens the PDF in a new tab."
              onClick={() => {
                setPreviewError(null);
                void openPdf(row.posting_id).catch((caught: unknown) => {
                  setPreviewError(
                    caught instanceof Error
                      ? caught.message
                      : "Could not open the résumé.",
                  );
                });
              }}
            >
              Preview
            </button>
            <button
              type="button"
              className={`${small} min-w-24 justify-center`}
              title={`Copies ${pdfPath}`}
              onClick={() => {
                copy("resume-path", "résumé path", pdfPath);
              }}
            >
              {flash === "resume-path" ? "Copied" : "Copy path"}
            </button>
            {canReveal ? (
              <button
                type="button"
                className={small}
                {...(folder === null
                  ? {}
                  : { title: `Show where the résumé is saved: ${folder}` })}
                onClick={onReveal}
              >
                Show in folder
              </button>
            ) : null}
          </div>
        )}
        {previewError === null ? null : (
          <p role="alert" className="mt-2 text-sm text-bad">
            {previewError}
          </p>
        )}
      </Section>

      {answersError !== null ? (
        <Section title="Your details">
          <p role="alert" className="text-sm text-fg-2">
            {answersError}
          </p>
        </Section>
      ) : model === null ? (
        <Section title="Your details">
          <p role="status" className="text-sm text-fg-2">
            Loading…
          </p>
        </Section>
      ) : (
        <>
          <Section title="Your details">
            <div className="grid grid-cols-2 gap-x-6">
              {model.details.map((detail, index) => (
                <Detail
                  key={detail.id}
                  detail={detail}
                  nth={index < 9 ? index + 1 : null}
                  copied={flash === detail.id}
                  onCopy={copy}
                />
              ))}
            </div>
            {model.permit.length === 0 ? null : (
              <details className="mt-2">
                <summary className="cursor-default py-1 text-xs text-fg-3">Work permit</summary>
                <div className="grid grid-cols-2 gap-x-6">
                  {model.permit.map((detail) => (
                    <Detail
                      key={detail.id}
                      detail={detail}
                      nth={null}
                      copied={flash === detail.id}
                      onCopy={copy}
                    />
                  ))}
                </div>
              </details>
            )}
            {model.unset.length === 0 ? null : (
              <details className="mt-2">
                <summary className="cursor-default py-1 text-xs text-fg-3">
                  {`${String(model.unset.length)} not set`}
                </summary>
                <ul className="py-1 text-sm text-fg-2">
                  {model.unset.map((label, index) => (
                    <li key={`${label}.${String(index)}`}>{label}</li>
                  ))}
                </ul>
              </details>
            )}
          </Section>

          {model.questions.length === 0 ? null : (
            <Section title="Common questions">
              <ul>
                {model.questions.map((question, index) => {
                  const short = isShortAnswer(question.value);
                  const number = model.details.length + index + 1;
                  const copied = flash === question.id;
                  return (
                    <li
                      key={question.id}
                      className="border-b border-divider last:border-b-0"
                    >
                      <button
                        type="button"
                        aria-label={`Copy ${question.question}: ${question.value}`}
                        title={
                          number <= 9 ? `Key ${String(number)}` : undefined
                        }
                        onClick={() => {
                          copy(question.id, question.question, question.value);
                        }}
                        className={`${quiet} grid w-full grid-cols-[1fr_auto] items-baseline gap-x-4 gap-y-1 py-2 text-left`}
                      >
                        <span className="min-w-0 text-sm text-fg-2">
                          {question.question}
                        </span>
                        {copied ? (
                          <span className="text-xs text-fg-3">Copied</span>
                        ) : short ? (
                          <span className="min-w-0 truncate text-right text-sm text-fg">
                            {question.value}
                          </span>
                        ) : (
                          <span />
                        )}
                        {short ? null : (
                          <span className="col-span-2 text-sm break-words whitespace-pre-wrap text-fg">
                            {question.value}
                          </span>
                        )}
                      </button>
                      {question.note === null ? null : (
                        <p className="pb-2 text-xs text-fg-3">
                          Note: {question.note}
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            </Section>
          )}
        </>
      )}
    </section>
  );
}
