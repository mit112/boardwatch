# What boardwatch can take from other people's AI job-search systems

**2026-12-03.** Inputs:
1. A two-pass dossier of 2026 Reddit posts on AI-assisted job search (61 numbered entries, January to December 2026,
   with repository leads). The dossier holds author claims. Many of its entries are unverified search leads.
2. A static read, on 2026-12-03, of twelve repositories it names (shallow clones, never executed). The heads read are in
   §5.

No personal application data is used. Every idea is judged as a product question for a user who applies to every lead
boardwatch delivers. The tickets are **T383–T406** in `docs/program/TICKETS-2026-09-22c.md`, and the owner's rulings
are in D-731.

---

## 1. What boardwatch already does that other builders arrived at

| What other builders recommend | Where | boardwatch today |
|---|---|---|
| Deterministic hard filters first, an LLM only for judgment | #19, last-job-search `ARCHITECTURE.md` | Catalogued rules with `ABSTAIN`. The opt-in judge must quote a verbatim JD substring. |
| Work authorization as evidence, not a score | dossier §G2, #55 | The keystone invariant (`CLAUDE.md`). |
| Never invent experience. A separate drafter and reviewer | #15, #61, ai-job-search | Authored facts only, a fabrication gate, and an independent read-back of each PDF (bar B4). |
| Freshness and open-status checks | §6, #24, career-ops `liveness-*.mjs` | ATS polling, a liveness re-check before delivery, a death probe, closure and reopen history. |
| Sample what the filters dropped | §G7, career-ops `discard-analytics.mjs` | Blind two-judge audits (D-436) and per-rule abstain rates. |
| Reusable application answers | #10, #45 | Saved answers and the form-question bank in the review page. |
| Same-JD duplicate warning | career-ops `precheck-duplicate.mjs` | Applied identical-JD twins on the lead (T125) and same-title folding. |
| Posting lifetime, lead aging, company hiring pace | career-ops `funnel-velocity.mjs`, open-jobs | The web panels T298, T307 and T308. |
| A response count with its denominator | career-ops `calibrate.mjs` | The Applied page prints "responded N of M", plus quiet (21 days) and follow-up dates. |
| The human submits | #38, #60 | Auto-apply is out of scope. |
| Postings are untrusted text for an LLM | ai-job-search `posting_guard.py` | The judge runs with no tools and no MCP servers, and its evidence must be verbatim. **But see §2 J.** |

---

## 2. What to build, and why (ticket ids in brackets)

### A. A read-only MCP server, and agent-first onboarding [T389–T391]
- **Source:** openroles `src/openroles/mcp.py` is a stdio JSON-RPC MCP server in 185 lines with no dependency. It has two
  tools with `readOnlyHint`, tool errors that never kill the server, and a `server.json` for the MCP registry. Others in
  the same direction: #2 (the author turned their tool into an MCP server), #16, #17, #7 Pinloop, and
  job-applications-tracker (runs the user's own Claude with the Gmail connector).
- **The idea:** The user's own Claude reads boardwatch's leads, evidence, coverage, frozen JD and résumé. Interview prep,
  company questions and gap questions then happen in the user's assistant, with no new LLM feature in boardwatch.
- **Agent-first onboarding (from Pinloop):** "Paste this sentence into your coding agent", and a CLI whose bare output
  is written for an agent. boardwatch's `guide` is most of the way there.
- **What boardwatch has:** `delivery/api.py` already builds every payload the web app reads. `store/db.py:get_readonly_engine`
  and `require_current_schema` are the sanctioned read-only path (`cli/arming_cmd.py` uses them).

### B. A cross-JD requirement gap report [T383–T384]
- **Source:** career-ops `jd-skill-gap.mjs` (zero-LLM, three buckets: existing, supported by résumé prose, gap) and
  ai-job-search's `/upskill`, which aggregates the tracked JDs, weights by fit and diffs against the last report.
  Dossier #40, #29 and #18.
- **What boardwatch has:** `tailor/coverage.py` gives per-lead `covered` and `missing` against the master résumé (with
  anti-echo), and the morning digest prints one lead's `missing`. Nothing aggregates.

### C. The application snapshot [T385–T386]
- **Source:** career-ops `outcome.mjs` archives `submitted_cv.md` and the posting beside the outcome journal. JobOps keeps
  the exact JD and submitted CV. Dossier #45 and #29.
- **What boardwatch has:** The queue folder (PDF copy, `job_description.txt`, `details.json` with a content hash) moves
  to `_applied/`, and `applications.posting_version_id` pins the JD version. **Missing:** the store binds no résumé
  artifact to the application. `artifacts.application_id` exists but is never written. The Applied page's "Open PDF"
  serves the canonical artifact, not the `_applied/` copy, so after a re-tailor it can show a résumé that was never
  sent. The persona that rendered the résumé is recorded nowhere.

### D. The outcome loop [T397–T400]
- **Source:** career-ops `calibrate.mjs` ("does your evaluation scoring predict your real outcomes?") and
  `funnel-velocity.mjs`. Their honesty rules are adopted in T398: in-flight applications are excluded from every rate,
  no rate is printed below a per-band floor, medians report right-censoring, and same-day catch-up entries are left out
  of medians. Also `rejection-latency.mjs`, `analyze-patterns.mjs`, and JobOps' stage catalog. Dossier #2, #35 (score
  "as good as chance"), #44 and #55.
- **What boardwatch has:** The status catalog, the append-only ledger, and the Applied page's count. **Missing:** a
  date for when an answer actually arrived (the web route stamps the time it was clicked), and any report joining
  outcomes to what boardwatch knew at delivery.

### E. Recent same-company applications on the lead [T401]
- **Source:** last-job-search `tools/throttle.py` (an employer with an open application is not surfaced again for a
  fortnight; one role per employer per run) and career-ops `company-history.mjs` (facts, never the words "ghost" or
  "risk").
- **What boardwatch has:** identical-JD twins (T125) and the all-time per-company panel (T308). **Missing:** "you
  applied to N other roles here in the last 30 days" on the lead.

### F. Per-lead freshness cues [T402]
- **Source:** open-jobs grades postings fresh, stale, **re-stamped** (an employer date newer than the crawler's first
  sighting) or ghost. career-ops `detect-reposts.mjs` uses two rules learned from false positives: a minimum span (one
  sweep's siblings are parallel openings, not reposts) and title **identity**, not similarity.
- **What boardwatch has:** `posted_days` and `first_seen` on the lead, and the lifetime panel (T307). **Missing:**
  re-stamp, reopen count and repost-under-a-new-id on the lead.

### H. A bundled board catalog large enough for a new user [T392, T393, T403]
- **The finding:** the bundled registry (`registry/companies.yaml`) has **37 entries**. The maintainer's fleet is
  user-local configuration, so a new user's `init` search covers 37 boards.
- **Source:** open-jobs' `slugs.json` is **CC0** and lists 75,660 live boards as of 2026-09-08 (the project shut down on
  2026-10-10). Five 1:1 providers boardwatch reads account for 18,900: Greenhouse 5,473, Workable 6,818, Ashby 3,048,
  Lever 2,203 and SmartRecruiters 1,358. Host-only entries (Workday 3,400, Oracle 118, Phenom 311, Jibe 164) need a
  resolver. Eightfold's 92 use a different slug form. datascry/openroles' data is **CC BY-SA 4.0**, whose share-alike
  term rules it out for the bundled data. openroles (aranculleton) warns that a guessed board can be another
  organisation's. career-ops `employers-gap.mjs` shares only board addresses back to a public registry.
- **Precedent here:** `lanes/github_lists.py` (D-291) turns an external list into a candidate file that a human reads
  before `companies import`.

### I. Saved job-alert emails as an intake [T404–T405]
- **Source:** career-ops `linkedin-watch.mjs` and `lib/linkedin-mail-drop.mjs`: a folder of saved `.eml`, `.txt` or
  `.mbox` alerts, with no Google account and base64 MIME parts decoded. `/comm/jobs/view/{id}` answers 307 to
  `/jobs/view/{id}`. Dossier #4 and #26.
- **What boardwatch has:** `lanes/linkedin.py:job_id_from_view_url` (already used by the job-apps lane for job-view
  URLs) and the guest body request. `LINKEDIN-CLOSURE-PLAN.md` governs.

### J. Text the posting hides from its reader (new finding) [T387–T388]
- **Source:** Two projects built this independently. openroles `_hidden.py` drops comments, scripts, `<noscript>`,
  `<template>`, `hidden`, `aria-hidden` and inline-style-hidden elements, following browser end-tag rules.
  ai-job-search `tools/posting_guard.py` also strips and flags zero-width and bidi controls and Unicode tag
  characters (U+E0000–E007F), which no reader sees and a model reads as ASCII.
- **What boardwatch has:** `core/html_text.py` drops only `<script>` and `<style>`. Hidden text therefore reaches the
  eligibility detectors, the judge's `jd_text`, tailoring's requirement echo and, after T389, the user's own assistant.
- **Why it matters:** An `INELIGIBLE` span quoted from text the user cannot see on the page breaks the spirit of "every
  check quotes the sentence it read". The judge runs with no tools, but it still reads any hidden instructions.

---

## 3. Not taken

| Idea | Reason |
|---|---|
| Interview notes and a question bank | Owner, 2026-12-03: handled personally per interview, not in this project. |
| A networking or referral CRM | Parked (T406). Outreach is deferred. Dossier #55 is the clearest signal in the set. |
| High-volume auto-apply, agents that send messages, cover letters | Out of scope. #35's bot had a 2.8% interview rate. |
| Multi-model draft → critique chains | The fabrication gate is deterministic and stronger. |
| A 0–10 fit score with a threshold | D measures calibration instead. last-job-search's `fit.py` keeps "would they call back" and "is it worth having" apart as a product, not a sum. boardwatch keeps eligibility and rank apart for the same reason. |
| A Google query builder | ATS boards are higher signal (#24). Discovery work is parked (D-532). |

---

## 4. Publicity (goal 2), now unparked (D-731)

What performed in the dossier was a first-person story, a number in the title, "built with Claude (Code)", open source,
and the process shown: #1 (2,935 votes), #33 (1,358), #2 (942), #24 (597), #9 (507). Honest-failure posts also draw
(#35), as does "what I made it refuse to do" (#22). Plan and order: T394–T396.

**Two mechanisms to borrow:**
- career-ops' **Hired Wall** (`hired-share.mjs`). The user drafts their own outcome story from data they already have,
  sees the exact payload and submits it themselves. Anonymity is asked, never defaulted to the most exposed level. Each
  hire is asked about once, and "never" is permanent.
- openroles' **MCP registry entry** (`server.json`): a listing as a distribution channel.

---

## 5. Repositories read (shallow clones, 2026-12-03; read, never run)

| Repository | Head | Licence | Read for |
|---|---|---|---|
| santifer/career-ops | e1054ec (2026-12-03) | MIT | calibrate, funnel-velocity, outcome, jd-skill-gap, detect-reposts, company-history, precheck-duplicate, employers-gap, linkedin-watch, hired-share |
| aranculleton/openroles | 83e874d (2026-11-11) | MIT | `mcp.py`, `_hidden.py`, `discover.py`, `server.json` |
| aranculleton/last-job-search | 10e77f8 (2026-12-03) | MIT | `ARCHITECTURE.md`, `tools/throttle.py`, `tools/fit.py` |
| MadsLorentzen/ai-job-search | 05f34ca (2026-12-03) | MIT | `tools/posting_guard.py`, `tools/security_guards.py`, `/upskill` |
| elliottdehn/open-jobs | 6f47bc0 (2026-10-10) | CC0 1.0 | `slugs.json`, the freshness grades, `build-ledger.py` |
| datascry/openroles | 14ed92c (2026-11-30) | MIT code, CC BY-SA 4.0 data | the data licence |
| DaKheera47/job-ops | 476514c (2026-12-02) | Commons Clause (not open source; ideas only) | the stage and outcome catalogs, the post-application router |
| kapantzak/job-applications-tracker | 8b527cc (2026-12-02) | MIT | Gmail sync through the user's own Claude connector |
| pinloop-ai/pinloop-cli | 9824930 (2026-10-26) | MIT (CLI only, server closed) | agent-first onboarding |
| vesaias/JobNavigator, lasha-kvara/Job-Hunter, muggl3mind/career-manager | 2026-10 to 12 | MIT | skimmed only; nothing taken beyond the above |
