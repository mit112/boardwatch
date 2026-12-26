---
name: boardwatch web
description: One job at a time, in its company's colour. One shipped sans. Dark designed first.
colors: "oklch(L C h); h is the company's hue, 250 with no job on screen"
colors-dark: {bg: ".215 .042 h", surface: ".275 .05 h", surface-2: ".245 .046 h", surface-3: ".36 .07 h", fg: ".975 .008 h", fg-2: ".83 .025 h", fg-3: ".79 .03 h", control: ".66 .06 h", primary: ".87 .13 h", primary-strong: ".91 .10 h", on-primary: ".2 .05 h", ok: ".87 .12 150", bad: ".82 .10 25", mark: ".90 .14 100", on-mark: ".22 .04 100", gold: ".84 .15 85", on-gold: ".22 .04 85", divider: ".40 .05 h", frame: ".46 .055 h"}
colors-light: {bg: ".955 .022 h", surface: ".99 .008 h", surface-2: ".93 .03 h", surface-3: ".885 .055 h", fg: ".22 .04 h", fg-2: ".42 .04 h", fg-3: ".45 .04 h", control: ".56 .06 h", primary: ".40 .13 h", primary-strong: ".34 .12 h", on-primary: ".985 .01 h", ok: ".38 .10 150", bad: ".42 .15 25", mark: ".90 .14 100", on-mark: ".22 .04 100", gold: ".84 .15 85", on-gold: ".22 .04 85", divider: ".86 .03 h", frame: ".76 .04 h"}
type: {family: Schibsted Grotesk, xs: 14px, sm: 16px, base: 17px, lg: 22px}
radius: {sm: 10px, md: 14px, lg: 18px}
---
# Design System: boardwatch web
Values live in `web/src/index.css` and `web/src/jobs.css`. Decision D-782.

## Colour

- Every neutral and the accent follow one hue, `--h`. `accent` equals `primary`; `warn` and `unknown` equal `fg-2`.
- The hue and the picture come from a hash of the company name (`lib/artwork.ts`): same name, same result, and they say nothing about the company.
  The picture is one of six patterns, hidden from screen readers. The name always stands beside it.
- `ok` (one requirement confirmed met), `bad` (a confirmed blocker or a failure) and `mark` (the employer's words a check read) keep their own hue.
  Unknown is quiet ink, never amber.
- `gold` is the gold tier and nothing else. The other tiers are words on a neutral ground, and a tier is never said by colour alone.
- Follows the system's light or dark until the reader chooses in View. The choice is kept in this browser.
- `__tests__/contrastTokens.test.tsx` recomputes, from `index.css`, both themes at all 360 hues: text 4.5:1 on all four surfaces, control edges and
  focus 3:1, frame 1.4:1 on page and panel, words on the main button and the highlighter 4.5:1.

## Type and shape

- One family, shipped with the page (OFL). Monospace only for paths and rule names. The four sizes above are for
  the interface. The job's title, the filter sentence and the facts scale with the window (`jobs.css`).
- No shadow scale: `shadow-card` is a 1 px edge. Only the hanging menus and the large artwork cast a shadow.

## The Jobs screen

- One job: company picture, company, title (three lines at most), pay, place, date, site, visa filings, warnings, then the actions.
  Below: skills, "Check first", the work in the employer's words, and the full job on request. "Up next" stands at the right.
- Apply opens the form and records nothing. Then the actions become "I applied", "Open the form again" and "Not yet", and the answers to copy appear.
- The session is said in one line above the job. "f" opens it as a sentence whose parts are choices. "See all" lists it, 50 jobs a page, with checkboxes.
- A job to apply to by hand has a tier, Gold, Silver, Bronze or Staffing, said with its reason above the company (D-826). The header counts the gold ones and
  opens them. The filters choose tiers, reasons inside a tier, and the kinds of work a title names (T538).
- Gold comes first, then jobs found in the last 3 days, then best match. "Newest first" and the date filter read the posting date (D-782, D-796).
- The More menu keeps apart: Senior roles, Set aside, Follow-ups due, Apply by hand, Auto-apply and Older jobs, then Filtered out, Needs you and Runs.
- View turns parts of the screen on and off, and says where Apply opens the form. Jobs and Applied fill the window and scroll inside themselves.
  Applied is drawn the same way: lists across the top, one application, the list at the right.

## Widths

- View remembers its parts apart for a full and a half window. Half is under 1500 px, or under 72% of the screen's width; "Up next" starts off there.
- 1500 px and under: filters in one column, one column of job text, no skills column in "See all".
- 1000 px and under: one column. "Up next" is gone; Applied puts its list above the record.
- 700 px and under: tighter header and padding, small artwork over the title.

## Motion
- A change of job or screen is the browser's cross-fade, 0.22 s; the artwork moves over 0.42 s. The page colour changes over 0.45 s. Controls use 150 ms.
  Reduced motion: no cross-fade, and only opacity transitions, at 100 ms.

## Keyboard
- `j` `k` next and previous, `o` open the form, `a` record, `s` skip, `l` later, `d` full job, `u` Up next, `1` to `9` copy an answer while applying.
  `f` or `/` filters, Escape back, `z` undo the last change.
- In "See all": `j` `k` or arrows move, `x` picks, Shift click picks a range, Escape clears.
- No key acts from a text field or an open menu, or with Cmd, Ctrl or Alt. A held key records and skips once.
  A 3 px accent ring marks focus. A key that changes the job moves focus to its title.

## Pages with the older layout

Filtered out, Runs, Needs you and Older jobs keep their framed panels, in the new colours at the home hue. Filtered out and Runs stand on the `DeskFrame` grid
(breakpoints 1400, 1700, 2100 px).
