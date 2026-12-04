import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, setApplicationStatus } from "../api/client";

/* T397: a 400 is a refusal of what the person sent, and the server's `{"error"}` says what to
   change ("2026-12-09 is in the future"); any other failure keeps "<status> from <path>". */
function respond(status: number, body: unknown): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve(
        new Response(typeof body === "string" ? body : JSON.stringify(body), { status }),
      ),
    ),
  );
}

describe("a refused request", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("says the server's reason on a 400", async () => {
    respond(400, { error: "2026-12-09 is in the future" });
    await expect(setApplicationStatus(1, "rejected")).rejects.toThrow(
      new ApiError(400, "2026-12-09 is in the future"),
    );
  });

  it("falls back to the status and path when a 400 carries no reason", async () => {
    respond(400, "not json");
    await expect(setApplicationStatus(1, "rejected")).rejects.toThrow(
      "400 from /api/applications/1/status",
    );
  });

  it("keeps the status and path for a failure that is not a refusal", async () => {
    respond(500, { error: "Traceback ..." });
    await expect(setApplicationStatus(1, "rejected")).rejects.toThrow(
      "500 from /api/applications/1/status",
    );
  });
});
