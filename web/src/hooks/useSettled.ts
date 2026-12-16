import { useEffect, useState } from "react";

/** `value`, once it has stopped changing for `delay` ms: holding `j` must not ask the server for
 *  every row passed. */
export function useSettled<T>(value: T, delay: number): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSettled(value);
    }, delay);
    return () => {
      window.clearTimeout(timer);
    };
  }, [value, delay]);
  return settled;
}
