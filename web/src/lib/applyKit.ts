import type { Answers } from "../api/types";

/*
 * What the Apply kit offers to copy, in the order it draws it. Pure, so the page and the panel
 * read one list: the keys 1 to 9 copy the first nine entries of `kitAnswerList`.
 *
 * A field with no value is not an answer: it never appears in `details`, only in `unset`, and
 * never in the copy list. A question's `note` is not part of an answer and never reaches
 * `value`.
 */

export interface KitDetail {
  /** Stable across renders and unique in the kit. */
  id: string;
  label: string;
  value: string;
}

export interface KitQuestion {
  id: string;
  question: string;
  value: string;
  /** Shown beside the row, never copied. */
  note: string | null;
}

export interface KitModel {
  details: KitDetail[];
  /** Work-permit fields. The common questions ask the same thing in an employer's words. */
  permit: KitDetail[];
  /** Labels of the fields the saved answers hold no value for. */
  unset: string[];
  questions: KitQuestion[];
}

/** A copyable entry, as the number keys see it. */
export interface KitAnswer {
  id: string;
  label: string;
  value: string;
}

/** Longest answer that stays on its question's line; a longer one wraps under it. */
export const SHORT_ANSWER_MAX = 32;

const BRANDS: Record<string, string> = { linkedin: "LinkedIn", github: "GitHub" };

export function fieldLabel(key: string): string {
  const brand = BRANDS[key.toLowerCase()];
  if (brand !== undefined) return brand;
  const words = key.replace(/_/g, " ").trim();
  return words === "" ? words : words.charAt(0).toUpperCase() + words.slice(1);
}

const isSet = (value: string | null | undefined): value is string =>
  value != null && value.trim() !== "";

export function isShortAnswer(value: string): boolean {
  return value.length <= SHORT_ANSWER_MAX && !value.includes("\n");
}

export function kitModel(answers: Answers): KitModel {
  const details: KitDetail[] = [];
  const permit: KitDetail[] = [];
  const unset: string[] = [];
  const take = (id: string, label: string, value: string | null | undefined, into = details) => {
    if (isSet(value)) into.push({ id, label, value });
    else unset.push(label);
  };
  for (const [key, value] of Object.entries(answers.identity)) {
    take(`identity.${key}`, fieldLabel(key), value);
  }
  answers.education.forEach((entry, index) => {
    for (const [key, value] of Object.entries(entry)) {
      // A second degree must not collide with the first one's labels.
      const suffix = answers.education.length > 1 ? ` ${String(index + 1)}` : "";
      take(`education.${String(index)}.${key}`, `${fieldLabel(key)}${suffix}`, value);
    }
  });
  for (const [key, value] of Object.entries(answers.work_auth)) {
    take(`work_auth.${key}`, fieldLabel(key), value, permit);
  }
  const questions = answers.questions
    .filter((question) => isSet(question.a))
    .map((question, index) => ({
      id: `question.${String(index)}`,
      question: question.q,
      value: question.a,
      note: question.note != null && question.note !== "" ? question.note : null,
    }));
  return { details, permit, unset, questions };
}

/** Everything the kit can copy, in the order it is drawn. */
export function kitAnswerList(answers: Answers | null): KitAnswer[] {
  if (answers === null) return [];
  const model = kitModel(answers);
  return [
    ...model.details.map(({ id, label, value }) => ({ id, label, value })),
    ...model.questions.map(({ id, question, value }) => ({ id, label: question, value })),
    ...model.permit.map(({ id, label, value }) => ({ id, label, value })),
  ];
}

/** The first nine, which the keys 1 to 9 copy. */
export function numberKeyAnswers(answers: Answers | null): KitAnswer[] {
  return kitAnswerList(answers).slice(0, 9);
}
