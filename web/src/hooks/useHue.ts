import { useLayoutEffect } from "react";

import { HOME_HUE, hueOf } from "../lib/artwork";

/** Puts the page in a company's colour, and back in its own when there is none or the screen closes. */
export function useHue(company: string | null): void {
  useLayoutEffect(() => {
    const root = document.documentElement;
    root.style.setProperty("--h", String(company === null ? HOME_HUE : hueOf(company)));
    return () => {
      root.style.setProperty("--h", String(HOME_HUE));
    };
  }, [company]);
}
