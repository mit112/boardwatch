import { useEffect, useState } from "react";

import { getFormQuestionBank } from "../api/client";
import type { FormQuestionBank } from "../api/types";
import { Panel } from "./desk/DeskFrame";

/*
 * T312: the questions employers ask most across open, eligible postings, and whether a standing
 * answer exists for each. Answering the top unanswered ones once speeds every fill. The page is
 * sent only the yes/no: the answers stay in the owner's local `answers.yaml`. Abstaining
 * postings are named apart and are not in any count.
 */

function status(answered: boolean | null): string {
  if (answered === null) return "Unknown";
  return answered ? "Answered" : "Unanswered";
}

export function FormQuestionBankPanel() {
  const [bank, setBank] = useState<FormQuestionBank | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getFormQuestionBank())
      .then((b) => {
        if (live) setBank(b);
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, []);

  if (failed) {
    return (
      <Panel title="Form questions">
        <p className="text-sm text-fg-2">Form questions could not be loaded.</p>
      </Panel>
    );
  }
  if (bank === null) return null;

  const { forms } = bank;
  return (
    <Panel
      title="Form questions"
      end={
        bank.unanswered === null ? undefined : (
          <span className="text-sm text-fg-3 tabular-nums">{`${String(bank.unanswered)} unanswered`}</span>
        )
      }
    >
      <p
        className="text-sm text-fg-2"
        title={`Counted over open eligible jobs. Left out, because every form asks them: ${bank.standard_fields.join(", ")}.`}
      >
        {`${String(bank.distinct)} ${bank.distinct === 1 ? "question" : "questions"} on ${String(forms.eligible)} eligible ${forms.eligible === 1 ? "form" : "forms"}. ${String(forms.abstain)} undecided ${forms.abstain === 1 ? "form is" : "forms are"} not counted. Answer once, in your answers file.`}
      </p>
      {!bank.answers_readable ? (
        <p role="alert" className="text-sm text-fg">
          Your answers file could not be read, so no question is marked answered or unanswered.
        </p>
      ) : null}
      {bank.questions.length === 0 ? (
        <p className="text-sm text-fg-2">No questions to show yet.</p>
      ) : (
        <ul className="divide-y divide-divider border-t border-divider text-sm">
          {bank.questions.map((q) => (
            <li key={q.question} className="flex items-baseline gap-4 py-3">
              <span className="min-w-0 flex-1 break-words text-fg">{q.question}</span>
              <span className={q.answered === true ? "text-fg-3" : "text-fg"}>{status(q.answered)}</span>
              <span
                className="w-10 shrink-0 text-right text-fg-3 tabular-nums"
                title={`On ${String(q.count)} open eligible ${q.count === 1 ? "form" : "forms"}`}
              >
                {String(q.count)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}
