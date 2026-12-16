const BUTTON =
  "inline-flex h-8 flex-none items-center rounded-sm border border-control px-2 text-sm text-fg hover:bg-surface-3 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

/*
 * Takes the place of the list's toolbar while jobs are picked, at the same height. It says what the
 * buttons will act on: the picked rows and nothing else. A row folded over more places is one job
 * here, and the bar says that the other places are left as they are.
 */
export function PickBar({
  count,
  morePlaces,
  moveLabel,
  onSkip,
  onMove,
  onCancel,
}: {
  count: number;
  /** Places the picked rows stand for beyond themselves, when the list shows repeats once. */
  morePlaces: number;
  moveLabel: string;
  onSkip: () => void;
  onMove: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="@container -mx-3 min-w-0 flex-1">
      <div role="group" aria-label="Picked jobs" className="flex items-center gap-2">
        <span className="flex min-w-14 flex-1 flex-col pl-1">
          <span className="text-sm whitespace-nowrap text-fg">{`${count.toLocaleString()} picked`}</span>
          {morePlaces > 0 ? (
            <span className="truncate text-xs text-fg-3">
              {`+${morePlaces.toLocaleString()} more ${morePlaces === 1 ? "place" : "places"} stay`}
            </span>
          ) : null}
        </span>
        <button type="button" onClick={onSkip} className={BUTTON}>
          Skip
        </button>
        <button type="button" onClick={onMove} className={BUTTON}>
          {moveLabel}
        </button>
        <button type="button" onClick={onCancel} className={`${BUTTON} @max-[30rem]:w-8 @max-[30rem]:justify-center`}>
          {/* On a narrow list the word gives way to a cross; the name stays. */}
          <span className="@max-[30rem]:sr-only">Cancel</span>
          <span aria-hidden="true" className="hidden @max-[30rem]:inline">
            {"\u00d7"}
          </span>
        </button>
      </div>
    </div>
  );
}
