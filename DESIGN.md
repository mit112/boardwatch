---
name: boardwatch web
description: Marked proof. Ink on a plain ground and one highlighter. The employer's words are serif, ours are sans. Dark first.
colors-dark: {page: "#0f0f0f", panel: "#1d1d1d", deep: "#2d2d2d", ink: "#ececec", ink-2: "#c6c6c6", ink-3: "#a6a6a6", frame: "#5a5a5a", rule: "#383838", control: "#8a8a8a", met: "#8fd6a3", blocker: "#f2a49c", mark: "#ffe27a"}
colors-light: {page: "#f1f1ed", panel: "#ffffff", deep: "#e9e9e6", ink: "#111111", ink-2: "#3d3d3d", ink-3: "#595959", frame: "#bdbdb8", rule: "#d4d4cf", control: "#7c7c78", met: "#14532d", blocker: "#9b1c1c", mark: "#e9f745"}
type: {label: 12px, body: 14px, job-text: 17px serif, job-title: 20px}
rounded: {controls: 2px, panels: 4px}
---

# Design System: boardwatch web

The values live in `web/src/index.css`; `contrastTokens.test.tsx` recomputes every text and surface pair from that file. This
document says what they are for. Decision D-772.

## The idea

A proof marked by hand. One highlighter, used only on the employer's words that a check read. Everything else is ink. **It is a tool to
read and decide with, not a page of text:** when a screen feels busy, take words out before changing the layout.

## Rules

1. **Dark is designed first,** at 2560x1300, then 1440x900. Light is kept correct and to the same contrast.
2. **Each panel has one purpose and says it in its title.** The Jobs screen is: the lists, the list, the job, "Check before you apply",
   "Apply kit". A panel sits on the page ground with a 1 px frame, 4 px corners, 24 px inside and 24 px between.
3. **Two line weights mean two things.** A frame says "another section". A rule says "another item". Nothing else draws a line.
4. **At most 600 words in view on Jobs** for a job text of ordinary length, and 350 outside the text.
5. **Only titles and section names are bold.** Four sizes: 12 for labels, 14 for the interface, 17 for the job text, 20 for the job title.
6. **Say a thing once.** No sentence that repeats its label, no fact that is true of most rows, no keyboard letters in the layout (they are
   in tooltips). A row fact that more than a third of the list would show is not shown.
7. **Unknown is quiet ink and the words "Not known".** Never amber, never a warning. Green is one requirement confirmed met. Red is a
   confirmed blocker or a failure. Nothing ever looks like an overall pass, and the four readings are never blended (D-617).
8. **Serif is the employer's words.** Their text keeps every word; headings and lists that lost their shape get it back.
9. **No large light blocks in dark.** Selected means the deep surface and a 4 px bar. The one filled control is the next real step.
10. **Spacing steps:** 4, 8, 12, 16, 24, 32, 48 px. Controls are 32 px high (40 in the job's action bar), list rows 64 px.

## The Jobs screen

- From 1400 px the panels stand side by side; below 1700 px the lists become a menu above the list. Below 1400 px the one-column page is drawn.
- A job is always selected and the rest follows it. Selecting records nothing. Opening the form records nothing, and only then does the
  kit ask "Did you send it?".
- Senior roles are their own list, never mixed into Next up (D-771).
- `j` `k` move, Enter goes to the job, Escape returns, `o` opens the form, `a` records, `s` skips, `r` reports, `/` searches, `1` to `9` copy an answer. Every
  write has one Undo. Focus never falls to the page body.

- Several jobs: Shift or Cmd click, Shift with the arrows, or `x`. Checkboxes exist only while something is picked, and the list's bar then holds the
  acts. The current job keeps its bar and ground: picked and current are never drawn alike.

## The other screens

- Same grid, same parts (`DeskFrame`, `ListRail`, `RecordList`, `Panel`): lists, list, record, side panels. A new screen starts from these.
- The first row is selected on arrival, and a record stays on screen when a write moves it to another list. The page follows it there.
- A list on the left replaces a filter chip. A search that finds nothing here says where it does.
- Charts and tables that belong to no row take the whole width. One short sentence a panel; longer caveats wait in "How this is counted".
- **An alarm that is true every day is not an alarm.** Runs compares a run with earlier ones of its sort and asks for something only when it is worse.

## Words

Job, never posting or lead. Next up, Apply by hand, Senior roles, Set aside. Met, Not met, Not known. Short: if a sentence can lose words, it does.

## Not here

Goals, streaks, badges, score rings, stat tiles, traffic lights, a second app, a command palette, web fonts, any dependency beyond React.
