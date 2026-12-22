import { isSafeHttpUrl } from "./format";
import type { ApplyPlace, Size } from "./viewChoices";

/*
 * Opening the employer's form. It never records anything.
 *
 * A window that is to be used again needs a handle, and a handle means no `noopener`: opened from
 * this page, the employer's page could send boardwatch itself elsewhere through `opener`. So it is
 * opened from an empty hidden frame, and all its `opener` reaches is that frame. Tested both ways.
 *
 * The frame has to be there before the press. A press lets the page and the frames it already has
 * open a window; one made during the press may not, and the browser blocks what it opens.
 *
 * A site that cuts the link to its opener (COOP `same-origin`) makes the handle read closed, so the
 * next job opens a new window.
 */

const TAB_NAME = "boardwatch-form";
/** Below this a form is not usable, so the window overlaps instead of shrinking further. */
const MIN_WIDTH = 480;

let frame: HTMLIFrameElement | null = null;
let side: Window | null = null;

function opener(): Window {
  if (frame === null || !frame.isConnected) {
    frame = document.createElement("iframe");
    frame.hidden = true;
    frame.title = "";
    document.body.append(frame);
  }
  return frame.contentWindow ?? window;
}

/** Make the frame, before any press. */
export function readyForms(): void {
  opener();
}

function newTab(url: string): void {
  window.open(url, "_blank", "noopener,noreferrer");
}

/** The half of the screen this window is not in. `availLeft` and `availTop` are not standard, but
 *  every desktop browser has them, and a second screen needs them. */
export function otherHalf(): { left: number; top: number; width: number; height: number } {
  const area = window.screen as Screen & { availLeft?: number; availTop?: number };
  const start = area.availLeft ?? 0;
  const end = start + area.availWidth;
  const onLeft = window.screenX + window.outerWidth / 2 < start + area.availWidth / 2;
  const left = onLeft ? Math.max(start, Math.min(window.screenX + window.outerWidth, end - MIN_WIDTH)) : start;
  const width = onLeft ? end - left : Math.max(MIN_WIDTH, window.screenX - start);
  return { left, top: area.availTop ?? 0, width, height: area.availHeight };
}

function besideThis(url: string): boolean {
  try {
    if (side !== null && !side.closed) {
      side.location.href = url;
      side.focus();
      return true;
    }
  } catch {
    // The page in it no longer lets itself be steered: open another.
  }
  const { left, top, width, height } = otherHalf();
  side = opener().open(
    "about:blank",
    "_blank",
    `popup,left=${String(left)},top=${String(top)},width=${String(width)},height=${String(height)}`,
  );
  // `== null`: a browser that blocks it answers null, and one without windows nothing at all.
  if (side == null) return false;
  try {
    // Size before place, or the browser moves a window that does not fit yet.
    side.resizeTo(width, height);
    side.moveTo(left, top);
  } catch {
    // It is open all the same.
  }
  side.location.href = url;
  return true;
}

/** Opens the form and says where, in words for the reader; null when the job has no safe link. */
export function openForm(url: string | null, place: ApplyPlace, size: Size): string | null {
  if (url === null || !isSafeHttpUrl(url)) return null;
  // Beside a window that fills the screen there is no room for another.
  if (place === "side" && size === "half") {
    if (besideThis(url)) return "Opened beside this window";
    newTab(url);
    return "The browser blocked the window beside this one, so it opened in a new tab";
  }
  if (place === "reuse" && opener().open(url, TAB_NAME) != null) return "Opened in your form tab";
  newTab(url);
  return "Opened in a new tab";
}
