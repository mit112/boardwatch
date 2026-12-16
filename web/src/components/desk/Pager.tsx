/*
 * "1–50 of 2,018" with Previous and Next. The two buttons stay focusable at the ends
 * (`aria-disabled`, not `disabled`): a button that disables itself under the reader's cursor drops
 * focus to `<body>`.
 */
const button =
  "h-8 rounded-sm border border-control px-3 text-sm text-fg hover:bg-surface-3 aria-disabled:cursor-default aria-disabled:text-fg-3 aria-disabled:hover:bg-transparent";

export function Pager({
  page,
  pageSize,
  total,
  onPage,
}: {
  /** 0-based. */
  page: number;
  pageSize: number;
  total: number;
  onPage: (page: number) => void;
}) {
  const last = Math.max(0, Math.ceil(total / pageSize) - 1);
  const first = total === 0 ? 0 : page * pageSize + 1;
  const end = Math.min(total, (page + 1) * pageSize);
  return (
    <div className="flex items-center justify-between border-t border-frame px-6 py-3 text-sm text-fg-3">
      <span className="tabular-nums" aria-live="polite">
        {first.toLocaleString()}–{end.toLocaleString()} of {total.toLocaleString()}
      </span>
      <span className="flex gap-2">
        <button
          type="button"
          aria-disabled={page <= 0}
          className={button}
          onClick={() => {
            if (page > 0) onPage(page - 1);
          }}
        >
          Previous
        </button>
        <button
          type="button"
          aria-disabled={page >= last}
          className={button}
          onClick={() => {
            if (page < last) onPage(page + 1);
          }}
        >
          Next
        </button>
      </span>
    </div>
  );
}
