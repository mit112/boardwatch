import { useImperativeHandle, useState, type Ref } from "react";

import { openPdf } from "../../api/client";
import type { Answers, QueueRow } from "../../api/types";
import { kitAnswerList, kitModel } from "../../lib/applyKit";
import { pathFromFileUri } from "../../lib/format";

/*
 * What a form asks for, one click from the clipboard. It only copies: nothing here types into an
 * employer's page. A question's note is shown and never copied, because it may warn against using
 * the answer again.
 */

export interface KitHandle {
  /** Copies answer number `n`, counted from 1. */
  copyNth: (n: number) => void;
}

export function Kit({
  row,
  answers,
  answersError,
  canReveal,
  onReveal,
  onCopied,
  onFail,
  ref,
}: {
  row: QueueRow;
  answers: Answers | null;
  answersError: string | null;
  canReveal: boolean;
  onReveal: () => void;
  onCopied: (what: string) => void;
  onFail: (message: string) => void;
  ref?: Ref<KitHandle>;
}) {
  const [last, setLast] = useState<string | null>(null);
  const copy = (id: string, label: string, value: string) => {
    void navigator.clipboard.writeText(value).then(
      () => {
        setLast(id);
        onCopied(label);
      },
      () => {
        onFail(`Could not copy ${label}.`);
      },
    );
  };
  const list = kitAnswerList(answers);
  // No dependency list: it always copies what is drawn.
  useImperativeHandle(ref, () => ({
    copyNth: (n: number) => {
      const entry = list[n - 1];
      if (entry !== undefined) copy(entry.id, entry.label, entry.value);
    },
  }));

  const pdf = pathFromFileUri(row.pdf_uri);
  const model = answers === null ? null : kitModel(answers);
  const number = (id: string): string | undefined => {
    const at = list.findIndex((entry) => entry.id === id);
    return at >= 0 && at < 9 ? `Key ${String(at + 1)}` : undefined;
  };
  const tile = (id: string, label: string, value: string, wide = false) => (
    <button
      key={id}
      type="button"
      className={wide ? "tile wide" : "tile"}
      title={number(id) ?? value}
      aria-label={`Copy ${label}: ${value}`}
      onClick={() => {
        copy(id, label, value);
      }}
    >
      <small>{last === id ? "Copied" : label}</small>
      <span>{value}</span>
    </button>
  );
  return (
    <section className="kit" aria-label="Have these ready">
      <h2>
        Have these ready<span>click to copy</span>
      </h2>
      {pdf === null ? (
        <p className="note">No résumé was built for this job.</p>
      ) : (
        <div className="resume">
          <button
            type="button"
            className="tile"
            title={`Copies ${pdf}`}
            aria-label={`Copy the résumé's path: ${pdf}`}
            onClick={() => {
              copy("resume", "the résumé's path", pdf);
            }}
          >
            <small>{last === "resume" ? "Path copied" : "Résumé for this job"}</small>
            <span>{pdf.split(/[/\\]/).pop() ?? pdf}</span>
          </button>
          <button
            type="button"
            className="quiet"
            onClick={() => {
              openPdf(row.posting_id).catch((caught: unknown) => {
                onFail(caught instanceof Error ? caught.message : "Could not open the résumé.");
              });
            }}
          >
            Open
          </button>
          {canReveal ? (
            <button type="button" className="quiet" onClick={onReveal}>
              Show in folder
            </button>
          ) : null}
        </div>
      )}
      {answersError !== null ? <p role="alert">{answersError}</p> : null}
      {model === null ? null : (
        <>
          {model.details.map((entry) => tile(entry.id, entry.label, entry.value, entry.value.length > 60))}
          {model.questions.map((entry) => (
            <div key={entry.id} className={entry.value.length > 60 ? "wide" : ""}>
              {tile(entry.id, entry.question, entry.value)}
              {entry.note === null ? null : <p className="note">{entry.note}</p>}
            </div>
          ))}
          {model.permit.map((entry) => tile(entry.id, entry.label, entry.value))}
          {model.unset.length === 0 ? null : (
            <p className="note wide">{`Not in your saved answers: ${model.unset.join(", ")}`}</p>
          )}
        </>
      )}
    </section>
  );
}
