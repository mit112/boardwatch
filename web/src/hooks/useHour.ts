import { useEffect, useState } from "react";

const LOOK_MS = 60_000;
const hourOf = (at: Date): number => Math.floor(at.getTime() / 3_600_000);

/** The time, moved on each hour: a tab can stay open for days, and the ages of its jobs move with it. */
export function useHour(): Date {
  const [hour, setHour] = useState(() => new Date());
  useEffect(() => {
    // Looked at each minute, not timed to the hour: a long timer is late after the computer sleeps.
    const timer = window.setInterval(() => {
      const now = new Date();
      setHour((held) => (hourOf(held) === hourOf(now) ? held : now));
    }, LOOK_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, []);
  return hour;
}
