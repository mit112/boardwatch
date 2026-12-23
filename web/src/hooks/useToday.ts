import { useEffect, useState } from "react";

const LOOK_MS = 60_000;

/** The time, moved on only when the reader's calendar day changes: a tab can stay open for days. */
export function useToday(): Date {
  const [today, setToday] = useState(() => new Date());
  useEffect(() => {
    // Looked at each minute, not timed to midnight: a timer that long is late after the computer sleeps.
    const timer = window.setInterval(() => {
      const now = new Date();
      setToday((held) => (held.toDateString() === now.toDateString() ? held : now));
    }, LOOK_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, []);
  return today;
}
