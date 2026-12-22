import { memo } from "react";

import { artworkOf } from "../../lib/artwork";

/** A company's picture. Decoration: its name always stands beside it. */
export const Sleeve = memo(function Sleeve({ company }: { company: string }) {
  const { ground, turn, shapes } = artworkOf(company);
  return (
    <svg className="sleeve" viewBox="0 0 200 200" aria-hidden="true">
      <rect width="200" height="200" fill={ground} />
      <g transform={`rotate(${String(turn)} 100 100)`}>
        {shapes.map(({ tag: Tag, ...shape }, i) => (
          <Tag key={i} {...shape} />
        ))}
      </g>
    </svg>
  );
});
