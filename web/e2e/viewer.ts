import { expect, test as base } from "@playwright/test";

import { startViewer, type Viewer } from "./server.mjs";

/*
 * One seeded store and one server PER TEST, so a test that records or skips a job cannot change what
 * another test sees. The store is the `verify` skill's synthetic one; nothing here can open the
 * owner's, because both directories are redirected into a scratch folder.
 */
export const test = base.extend<{ viewer: Viewer }>({
  // Playwright reads a fixture's dependencies from its first parameter, so it must be a pattern.
  // eslint-disable-next-line no-empty-pattern
  viewer: async ({}, provide) => {
    const { stop, ...viewer } = await startViewer();
    try {
      await provide(viewer);
    } finally {
      await stop();
    }
  },

  // A job's links point at employers' sites, and `reveal` opens a real Finder window on the machine
  // running the test. Neither may happen; a test that needs one answers the route itself.
  context: async ({ context }, provide) => {
    await context.route(
      (url) => url.hostname !== "127.0.0.1",
      (route) => route.abort(),
    );
    await context.route(/\/api\/.*\/reveal$/, (route) => route.abort());
    await provide(context);
  },
});

export { expect };
