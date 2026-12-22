import { Icon } from "./Icon";
import type { IconName } from "./Icon";

/** `ok` is only ever "a check came back clear". `quiet` is "nothing was said", never "all clear". */
type Tone = "ok" | "unknown" | "bad" | "quiet";
export interface Mark {
  label: string;
  tone: Tone;
}

/*
 * One reading, as an icon and a sentence. The tone is carried by the ICON'S SHAPE and the WORDS as
 * well as the colour (SC 1.4.1): a cross and a dash read the same in
 * grayscale, and the sentence says the same thing a third time for a screen reader.
 *
 * Plain text rather than an outlined badge on purpose. A row used to carry up to six bordered
 * chips, which turned a list the reader scans into a list of boxes; one sentence per row is what
 * the next decision needs.
 */
/* `ok` has no icon: "No blocker found" and "Ready" confirm nothing, so nothing is ticked. */
const ICONS: Record<Tone, IconName | null> = { ok: null, unknown: "dash", bad: "x", quiet: "dash" };
const COLORS: Record<Tone, string> = {
  ok: "text-fg-2",
  unknown: "text-unknown",
  bad: "text-bad",
  quiet: "text-fg-3",
};

export function StatusMark({
  mark,
  size = "sm",
  className = "",
}: {
  mark: Mark;
  size?: "sm" | "md";
  className?: string;
}) {
  const icon = ICONS[mark.tone];
  return (
    <span
      className={`inline-flex items-start gap-1.5 ${size === "md" ? "text-sm" : "text-[0.8125rem]"} leading-snug ${COLORS[mark.tone]} ${className}`}
    >
      {icon === null ? null : <Icon name={icon} size={size === "md" ? 16 : 14} className="mt-[0.2em]" />}
      <span>{mark.label}</span>
    </span>
  );
}
