import { cleanup, configure } from "@testing-library/react";
import { afterEach } from "vitest";

/*
 * jsdom implements no `matchMedia`, and `useMediaQuery` reads it on EVERY render — so without a
 * stub the queue page throws before any assertion can run.
 *
 * It answers `true`, which pins the tests at the `lg` tier: the detail pane is a column beside the
 * list and nothing on the page is `inert`. That is the tier where "the queue beside it is
 * unaffected" is a claim worth testing — below `lg` the pane is a full-screen sheet and the list
 * behind it is inert by design, so querying for a surviving row there would answer a different
 * question.
 */
function stubMediaQueryList(query: string): MediaQueryList {
  return {
    // The desk (`DeskPage`, from 1400 px) has its own tests, which answer this one for themselves.
    matches: query !== "(min-width: 1400px)",
    media: query,
    onchange: null,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    addListener: () => undefined,
    removeListener: () => undefined,
    dispatchEvent: () => false,
  };
}

window.matchMedia = stubMediaQueryList;

// A CI runner can be five times slower than usual, and no test here is about speed: one second for
// an element to appear, the default, then fails a page that is only late.
configure({ asyncUtilTimeout: 5_000 });

// `globals` is off, so React Testing Library cannot register this for itself.
//
// `sessionStorage` is cleared with it, and that is isolation rather than tidiness: the queue page
// now remembers its filters, its sorts and the review lane's fold there, and jsdom shares one
// storage across every test in a file — so without this one test's click would silently satisfy
// (or contradict) the next one's arrange step.
afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  // The same isolation for the two per-viewer conveniences kept in `localStorage` — the answers
  // panel's open state and the saved views — which would otherwise leak between tests of a file.
  window.localStorage.clear();
});
