import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/*
 * Where Apply opens the form. The one property that matters: a window we keep a handle on is opened
 * from the empty hidden frame and never from this page, whose `opener` could then be steered.
 */
interface FakeWindow {
  closed: boolean;
  location: { href: string };
  focus: () => void;
  resizeTo: (w: number, h: number) => void;
  moveTo: (x: number, y: number) => void;
}
const URL_A = "https://jobs.example/a";
const URL_B = "https://jobs.example/b";
let calls: string[] = [];
let blocked = false;
const windows: FakeWindow[] = [];
const fake = (): FakeWindow => {
  const made: FakeWindow = {
    closed: false,
    location: { href: "about:blank" },
    focus: () => calls.push("focus"),
    resizeTo: (w, h) => calls.push(`resize ${String(w)}x${String(h)}`),
    moveTo: (x, y) => calls.push(`move ${String(x)},${String(y)}`),
  };
  windows.push(made);
  return made;
};

async function load() {
  vi.resetModules();
  const module = await import("../lib/openForm");
  const create = document.createElement.bind(document);
  vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
    const element = create(tag);
    if (tag === "iframe") {
      Object.defineProperty(element, "contentWindow", {
        value: { open: (url: string, name: string, features?: string) => {
          calls.push(`frame open ${url} ${name} ${features ?? ""}`.trim());
          return blocked ? null : fake();
        } },
      });
    }
    return element;
  });
  return module;
}

beforeEach(() => {
  calls = [];
  windows.length = 0;
  blocked = false;
  vi.spyOn(window, "open").mockImplementation((url, name, features) => {
    calls.push(`page open ${String(url)} ${String(name)} ${String(features)}`);
    return null;
  });
  // The left half of a 2560 x 1440 screen.
  vi.stubGlobal("screen", { availLeft: 0, availTop: 25, availWidth: 2560, availHeight: 1415 });
  Object.assign(window, { screenX: 0, outerWidth: 1280 });
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

describe("beside this window", () => {
  it("opens once, on the other half, from the frame, sized before it is placed, and later jobs use it again", async () => {
    const { openForm } = await load();
    expect(openForm(URL_A, "side", "half")).toBe("Opened beside this window");
    expect(calls).toEqual([
      "frame open about:blank _blank popup,left=1280,top=25,width=1280,height=1415",
      "resize 1280x1415",
      "move 1280,25",
    ]);
    expect(windows[0]?.location.href).toBe(URL_A);
    openForm(URL_B, "side", "half");
    expect(windows).toHaveLength(1);
    expect(windows[0]?.location.href).toBe(URL_B);
    expect(document.querySelectorAll("iframe[hidden]")).toHaveLength(1);
  });

  it("opens another once the first is closed, or its page has cut the link", async () => {
    const { openForm } = await load();
    openForm(URL_A, "side", "half");
    (windows[0] as FakeWindow).closed = true;
    openForm(URL_B, "side", "half");
    expect(windows).toHaveLength(2);
    Object.defineProperty(windows[1], "location", { get: () => { throw new Error("cross-origin"); } });
    expect(openForm(URL_A, "side", "half")).toBe("Opened beside this window");
    expect(windows).toHaveLength(3);
  });

  it("takes the left half when this window is on the right", async () => {
    Object.assign(window, { screenX: 1280 });
    const { otherHalf } = await load();
    expect(otherHalf()).toEqual({ left: 0, top: 25, width: 1280, height: 1415 });
  });

  it("says so when the browser blocks it, and opens a tab with no way back", async () => {
    const { openForm } = await load();
    blocked = true;
    expect(openForm(URL_A, "side", "half")).toContain("blocked");
    expect(calls.at(-1)).toBe(`page open ${URL_A} _blank noopener,noreferrer`);
  });

  it("opens a tab when this window fills the screen", async () => {
    const { openForm } = await load();
    expect(openForm(URL_A, "side", "full")).toBe("Opened in a new tab");
    expect(calls).toEqual([`page open ${URL_A} _blank noopener,noreferrer`]);
  });
});

describe("in a tab", () => {
  it("one tab is used again by its name, and is opened from the frame too", async () => {
    const { openForm } = await load();
    expect(openForm(URL_A, "reuse", "half")).toBe("Opened in your form tab");
    expect(calls).toEqual([`frame open ${URL_A} boardwatch-form`]);
  });
  it("a new tab each time has no way back to this page", async () => {
    const { openForm } = await load();
    openForm(URL_A, "tab", "half");
    expect(calls).toEqual([`page open ${URL_A} _blank noopener,noreferrer`]);
  });
});

it.each([null, "javascript:alert(1)", "data:text/html,x", "/relative"])("opens nothing for %s", async (url) => {
  const { openForm } = await load();
  for (const place of ["side", "reuse", "tab"] as const) expect(openForm(url, place, "half")).toBeNull();
  expect(calls).toEqual([]);
});
