# boardwatch user guide

The [README](https://github.com/mit112/boardwatch/blob/main/README.md) is the overview. This guide is the reference for each part of
boardwatch, in the order you meet them. `boardwatch guide` prints the full command reference
for your installed copy.

- [Your first run, in detail](#your-first-run-in-detail)
- [How it works](#how-it-works)
- [The daily pipeline](#the-daily-pipeline)
- [Eligibility audit](#eligibility-audit)
- [What changed since you last looked](#what-changed-since-you-last-looked)
- [Your funnel](#your-funnel)
- [Where you stand](#where-you-stand)
- [Take your data with you](#take-your-data-with-you)
- [The review app's pages](#the-review-apps-pages)
- [The Jobs page](#the-jobs-page)
- [Configuration](#configuration)
- [Tailor a résumé](#tailor-a-résumé)
- [Career-profile bundle (advanced, optional)](#career-profile-bundle-advanced-optional)
- [Supported boards](#supported-boards)

## Your first run, in detail

`boardwatch init` is interactive. Pick **[1] Starter set** to watch 15 well-known boards in one
keystroke, **[2] Search registry** to pick from the curated registry and the probed board catalog
(a catalog board you pick is probed first and left out if it does not answer), or **[3] Paste** any
`provider:slug` or board URL. Then paste your résumé text or a short profile, a few target and
excluded titles, and locations. The eligibility questions are optional (you can answer them
later). Last, name your field for the role filter: `software` uses the bundled role knowledge,
any other name asks for your own role families, and blank leaves the filter off. On the
starter set the first `scan` takes well under a minute (about 30 s and 3,200 postings when this
was written), and the first `top` about two minutes, because it reads and evaluates every new
posting once; after that `top` answers in a second or two.

Two settings most people want next, both in `boardwatch profile edit`: a **target seniority
band** (`entry`, `mid` or `senior`; the default `any` leaves the seniority filter off) and
**target countries** (ISO-3166 alpha-3 codes such as `USA`), without which the country-based
location filters stay off.

`top` only looks: it marks nothing seen, so you can run it as often as you like without costing
`run` a lead. `top --record` marks what it shows, and a lead it marked stays off `run`'s shortlist
and off the next `top` for `seen_ttl_days` (7 by default), so the same job is not served twice.

New here? `boardwatch guide` prints the full command reference, generated from your installed
copy. It is written for a coding agent working on your behalf, so it also says what each command
reads and writes; `boardwatch skill` prints a short skill file for that agent to save.

## How it works

```
   init ──▶ scan ──▶ top ──▶ show <id> ──▶ track
   │        │        │        │             │
   companies fetch    rank on   full posting + record what
   + profile boards   demand    score breakdown you did
```

- **`init`**: one-time setup. Choose companies (starter set / registry search / paste),
  then your profile (résumé text, target titles, excludes, locations, remote-only).
- **`scan`**: fetches every watched board through a polite fetcher (per-host pacing,
  retries with backoff, conditional `If-None-Match`/`If-Modified-Since` so unchanged
  boards cost a `304`), then applies each board transactionally. Prints a one-line summary.
- **`top [N]`**: ranks open postings against your profile *right now* (weights are read
  live), newest-and-most-relevant first, with a one-line "why".
- **`show <id>`**: the full posting plus a per-component score table (skill coverage,
  title match, recency, location fit) and the eligibility audit with quoted evidence.
- **`track`**: record what you did with a posting — `add`, `status`, `list`, `log` — so a
  lead you already applied to doesn't resurface tomorrow. See [Your funnel](#your-funnel).
- **`eligibility`**: `facts` / `policy` to tell boardwatch your situation, `run` to
  evaluate open postings, `summary` for a funnel of what the catalog matched. See
  [Eligibility audit](#eligibility-audit).
- **`companies`**: `add` / `remove` / `search` / `list` / `import` / `export` your watched
  boards. `boardwatch companies add https://boards.greenhouse.io/acme` just works.
- **`doctor`**: per-board connectivity and freshness, plus a local DB integrity check. It also
  prints where the store lives, its size and the free space on that drive, and warns when the free space is less
  than the store's size. On macOS it says when the store is on a removable drive, and when a folder a run uses
  needs your permission before a background job can open it. These notes do not change its exit code.
- **`config show` / `config set`**: tune politeness and ranking weights (see below).
- **`run`** and **`web`**: the whole pipeline as one scheduled command, and the local review page
  for what it delivered. See [The daily pipeline](#the-daily-pipeline).
- **`guide`** / **`skill`**: the full command reference and a short agent skill file, both
  generated from your installed copy.

### Ranking, briefly

Each posting gets a 0–1 score: a weighted blend of **skill coverage**, **title match**
(fuzzy), **recency** (exponential decay), and **location fit**. Undefined components
renormalize away, so a sparse profile still ranks sensibly. Nothing is precomputed:
change a weight and the next `top` reflects it. `show <id>` prints the exact arithmetic.

The score orders postings only within a tier. Tier 1 is a posting in your field that the
eligibility audit decided `eligible`, tier 2 one in your field it left `uncertain`, and tier 3
everything else still visible. With a target seniority band of `entry`, tier 0 comes first: an
in-field posting whose title or description says in so many words that it is entry level, or a
new-grad title with a software word that boardwatch could not place and the final judge cleared. So
a decided posting can list above an undecided one that scores higher.

## The daily pipeline

`scan` and `top` answer "what is new and worth a look". **`boardwatch run`** does the whole job
in one command: it scans, evaluates eligibility, ranks, re-checks that each shortlisted posting
is still live, and renders a tailored one-page résumé PDF for every lead it puts in the apply
lane.
**`boardwatch web`** then opens those leads in a local review page.

It needs a résumé to tailor, which you write once as structured YAML — boardwatch never parses
a PDF or Word file:

```bash
boardwatch tailor init       # scaffold {config_dir}/resume.yaml, then edit it
boardwatch tailor validate   # confirm it loads: entry and bullet counts, detected skills
boardwatch run --top 10      # scan → eligibility → rank → liveness → tailored PDFs
boardwatch web               # review the delivered leads in your browser
```

Edit two files in your config directory before the first `run` (`init` and `tailor init` print
their paths):

- **`resume.yaml`** — your skills and your experience entries and bullets: the only text a
  tailored résumé selects from. Its first `header` line is also your name in each PDF's file
  name and metadata, unless `answers.yaml` sets `identity.full_name`.
- **`resume_template.tex`** — the page layout, and the source of the name, contact line and
  education block printed at the top of the page. `init` wrote a starter copy, and a run
  refuses it, naming every placeholder it still finds, until its sample identity is replaced
  ("Your Name", "555 555 5555", "you@example.com", the city, the sample links, the courses)
  and its `% BOARDWATCH-STARTER-TEMPLATE` line is deleted. Replace the GPA and dates too:
  they are not checked, because a real value can equal a sample one. The name the header
  prints must also be the name above (`answers.yaml` or `resume.yaml`), or `tailor run`
  refuses rather than file your page under a different name.

What a run leaves behind:

- **`~/boardwatch-queue/`** — one folder per delivered lead, holding its tailored PDF, the job
  description, a link to the posting (`apply.webloc` on macOS, `apply.url` on Windows,
  `apply-link.txt` elsewhere) and a `details.json`. Leads a check could not clear wait in
  `_review/`, without a PDF, for you to read first; what you act on moves to `_applied/`,
  `_skipped/` or `_reported/`, and leads you will apply to yourself (an account-wall board, say)
  move to `_manual/`.
- **`~/boardwatch-applications/<date>/`** — the day's render folders, a `morning-<run>.md`
  summary, and a `funnel-<run>.md` that accounts for every posting the run considered.

The review app reads that queue. It lists the apply and review lanes with each lead's PDF,
job description and eligibility evidence, and marking a lead **applied** there keeps it from
resurfacing, just like `track`. It binds `127.0.0.1` only and authenticates with a token kept in
`{config_dir}/web-token`, so the URL it prints can be bookmarked. An optional
`{config_dir}/answers.yaml` fills a copy-to-clipboard panel with the answers every application
form asks for; nothing is ever typed into an employer's page.

Schedule `run` once a day and it becomes an unattended driver: see
[the unattended run guide](https://github.com/mit112/boardwatch/blob/main/docs/unattended-run.md)
for launchd, cron and systemd recipes, the heartbeat URL, and what a normal day's exit code
means.

For an extra same-day delivery, repeat `scan --provider` for the boards you want, then use
`run --no-scan --fresh-hours 8`. The hours must be an integer of at least 1. Only postings first
found within that window enter ranking. A fresh pass skips nightly maintenance and volume alarms
and never sends the nightly success heartbeat. See the [same-day scheduling recipe](unattended-run.md#deliver-newly-found-jobs-during-the-day).

## Eligibility audit

Ranking tells you how well a posting fits. The eligibility audit tells you whether you
could apply at all, and shows its work.

You describe your situation once, in the catalog's own vocabulary:

```bash
boardwatch eligibility facts set work_authorization.status needs_sponsorship
boardwatch eligibility facts set work_authorization.jurisdiction us
boardwatch eligibility facts set highest_degree bachelor
boardwatch eligibility facts set field_of_study computer_science
boardwatch eligibility facts set employment_type_preference fte_only
boardwatch eligibility policy set work_auth blocker   # treat this family as disqualifying
```

You can also record US nursing licences locally. These records do not affect eligibility
decisions or go to the eligibility judge. Each command replaces the whole inventory.
Use `complete: false` for a partial list. Use `null` to remove the declaration.

```bash
boardwatch eligibility facts set professional_licences '{"complete":false,"entries":[{"type":"rn","jurisdiction":"US-TX","status":"active"}]}'
boardwatch eligibility facts
```

Use one entry per `rn` or `lpn` and issuing state (including DC). Choose `active`, `pending`,
`eligible_to_obtain`, `expired` or `not_held`. You can separately declare `eligible_to_obtain`
as a boolean, `obtainable_within_days` as a nonnegative integer, `expires_on` as YYYY-MM-DD,
and `compact` as `nlc` for an active licence with declared multistate privileges.
No licence numbers are accepted. To declare no credentials, use
`'{"complete":true,"entries":[]}'`.

Work authorization needs both its `status` and its `jurisdiction`: with either one missing, its
rules abstain (`uncertain`) instead of deciding.

`status` says what you may do today, and `needs_sponsorship` says whether a new employer would have to
sponsor you. If you hold a work permit that lets you work now but need a sponsor to change jobs or to
stay (OPT, STEM OPT, H-1B, TN, a UK Skilled Worker visa), set both:

```bash
boardwatch eligibility facts set work_authorization.status ead_or_similar
boardwatch eligibility facts set work_authorization.needs_sponsorship true
```

Use the status `needs_sponsorship` only if you cannot work in that country until an employer sponsors
you. It answers "must be authorized to work in the US" with `unmet`, so a permit holder who picks it
loses postings that only ask for authorization. Either way, a posting that refuses sponsorship is
`unmet`.

Then `boardwatch eligibility run` reads each open posting for catalogued requirements
(visa sponsorship, security clearance, degree, years of experience, employment type,
internships, location, and more),
resolves them against your facts, and stores a verdict. `boardwatch show <id>` prints it
with the receipts:

```console
Eligibility: ineligible
  unmet · required: work authorization / sponsorship
      quote: "This role is not able to sponsor employment visas now or in the future."
```

Three properties are deliberate:

- **Evidence-linked.** Every requirement carries the exact sentence it was read from,
  sliced from the posting version that was evaluated. Nothing is paraphrased or invented.
- **Deterministic by default.** The same posting and the same facts always produce the same
  verdict. Out of the box there is no language model in the loop and nothing to hallucinate:
  the vocabulary and rules are a versioned catalog, and a verdict is invalidated and
  recomputed only when your profile or the catalog changes. There is an **opt-in,
  off-by-default** model-assisted final gate inside `run` (`gate.enabled`, which calls your own
  `claude` CLI): it can withhold a lead it reads as ineligible, quoting the sentence it relied
  on, and when it reads a posting as eligible it can release into the apply lane a lead held
  for review only because the rules found no requirements to read or could not decide its
  experience bar. Turning it off stops new judge calls; the readings it already recorded keep
  applying to ranking and to the lanes.
- **Honest.** A clean posting reads as "no flags", never as a guarantee. "no flags" means
  only that no catalogued disqualifier was found, not that you are cleared to apply, and
  ambiguous wording reads as "check" rather than a false all-clear.

`boardwatch eligibility summary` shows the funnel (how many postings were evaluated, the
verdict split, and what fired per family) so you can watch the catalog working before you
trust a hidden count. By default `top` hides postings that are ruled out and reports the
count; `top --include-ineligible` shows them.

Every change to your facts, your policy or the rules re-evaluates the open postings under a new
identity, and the old rows stay. `boardwatch eligibility archive` counts the old rows it can move,
and `--apply` moves them to `archive/eligibility.db` in the data directory, checking each copy
against its original before the store's copy is deleted. It moves a row only where the current
identity has already re-evaluated the same open posting's current version, so no command's answer
changes. It keeps the two newest superseded identities (`--keep`), every row of a closed posting
or an older version, every row an LLM verdict refers to, and the rows of your latest runs. Run it
with no `boardwatch run` in progress (it refuses otherwise). The store file shrinks only after a
`VACUUM` run with no boardwatch process open.

`top` also hides postings whose **title** is not a software role — a "Deal Strategist" or an
"Asset Tracking Technician" that fuzzy title matching would otherwise float to the top. The
same rule applies to `notify`. This filter is deliberately loud rather than silent: the count
appears under the table, `stats` reports it, `show <id>` tells you what the gate made of any
posting, and `top --include-non-swe` lists the hidden rows with the exact title text that
vetoed each one. A title that gives no signal either way is never filtered — it is scored
normally, so a genuine software job with an unusual title is not at risk.

`top` can also hide postings whose title names a **seniority band above the one you target** — a
"Distinguished Engineer" or a "Vice President, Engineering" that would otherwise crowd out the roles
you can actually get. This is **off until you ask for it**: the profile field `target_seniority_band`
is one of `entry`, `mid`, `senior` or `any`, it defaults to `any`, and on `any` the gate short-circuits
before reading a single title. Set it with `boardwatch profile edit`. Like the role gate it is loud:
the count appears under the table, `stats` reports it, `show <id>` explains any posting, and
`top --include-over-seniority` lists the hidden rows with the title text that decided each one.

On `entry`, a title that plainly says new grad, early career, entry level or junior is never hidden
for a level word beside it: "Software Engineer II, Early Career" stays, whether the "II" is one of
your excluded titles or a level the gate reads. So does a title that hires at rung I as well as
above it ("Software Engineer I/II"). Rung I beside a senior word is not enough ("Senior Software
Engineer I" is a senior job), a manager's title stays hidden, and your other excluded titles always win.

Only a confident hit hides a posting; an unresolved level token abstains rather than guessing.
Level-aware gating is optional and documented in [configuration](https://github.com/mit112/boardwatch/blob/main/docs/configuration.md#level-aware-gating).

**The application form is not part of the posting boardwatch reads**, and on a Greenhouse board
a form question stating a citizenship, US-person or export-control requirement holds the lead for
you to read rather than writing a verdict — a form is not the posting an evidence chain can quote
from. On every other board the form is invisible, so a requirement that lives only there is a
permanent miss, and your own read of the form before you apply is the last gate.

**A posting that has been taken down does not always answer as gone:** a dead Ashby page answers
HTTP 200 with an empty shell, and a dead Greenhouse page redirects to an error URL that also
answers 200, so the per-URL liveness re-check reads both as alive. What closes them is absence
from the company's own job list — seen in a scan of a board you watch, or through that ATS's list
endpoint — so a stored URL with no board behind it can sit open indefinitely.

## What changed since you last looked

`boardwatch scan` records every appearance, disappearance and body revision in an
append-only ledger. `digest` reads the ledger from wherever you left off:

```bash
boardwatch digest          # new, reopened, updated, and a closed count
boardwatch digest --peek   # the same view without consuming it
boardwatch top --new       # rank only the postings first seen since your last digest
```

The cursor is an event id, not a timestamp, so a clock change or a missed day cannot skip
or repeat a window.

## Your funnel

boardwatch never applies for you. It records what you did, so the state stays yours:

```bash
boardwatch track add 42                    # start tracking a posting
boardwatch track status 1 applied          # move it, with an immutable ledger entry
boardwatch track status 1 interviewing --note "phone screen booked"
boardwatch track status 1 rejected --at 2026-11-28   # dated when the answer came, not today
boardwatch track status 1 interviewing --stage technical
boardwatch track list --status applied
boardwatch track log 1                     # the full history for one application
```

Marking a lead applied, in the review app or with `track add <#> --status applied`, records what
was sent on that ledger entry: which tailored résumé was delivered, the SHA-256 of its PDF as it
was at that moment, the persona and profile bundle that rendered it, and what boardwatch showed
for the lead (score, verdicts, lane, coverage). A later re-tailor of the same lead writes a new
résumé and can overwrite the PDF in place, so this entry is how you tell which file went out.
`track log <id> --json` shows it as `detail_json.sent`.

A status change is dated the moment you make it unless you say otherwise. Log an answer that came
last week with `--at`, or by setting the **Dated** field beside the status on the Applied page
before you change it, so the time it took reads true. A day after today, or before the
application's last status change (or its submission), is refused, with the reason. A move to
`interviewing` can name its stage (`--stage`, or **Stage** on the page): recruiter_screen,
assessment, technical, onsite or final. The status stays `interviewing`. To record a later round,
use `track status <id> interviewing --stage onsite`; the page records a stage only with the move
into `interviewing`. Applications imported from another tool,
and anything marked before this was recorded, have no `sent`. A PDF that could not be read is
recorded with the reason, and the mark still goes through.

Already applied to some of these through another tool? Import that history once and those roles
stop re-surfacing. The file is a plain CSV or JSONL with the columns `company`, `title`, `url`,
`applied_at`, `status` — whatever you are migrating from, you can produce it:

```bash
boardwatch track import history.csv --dry-run --report audit.jsonl
boardwatch track import history.csv --report audit.jsonl
```

A row is matched on its url, or — with `--allow-title-match`, which is weaker because one title
at a large employer can cover several requisitions — on company and title. When that weaker key
does cover several, the row is recorded against none of them: marking a job applied removes it
from the queue for good, so guessing which requisition you meant is the one mistake you could not
find afterwards. Nothing is dropped silently: every row is counted as matched, already present,
unmatched, malformed or ambiguous, and `--report` writes each one out with the key that matched
it and the jobs it covered. Re-running the same file writes nothing.

## Does the score predict answers?

```bash
boardwatch stats outcomes          # the tables
boardwatch stats outcomes --json
boardwatch stats outcomes --fast-rejections   # rejections within 48 h, and the rules that abstained
```

`stats outcomes` asks whether employers answered the applications boardwatch scored higher more
often. It reads each application's history since you last marked it applied (a re-application
after a withdrawal starts fresh) and what was recorded when you marked it applied (score, lane,
provider, persona, coverage, judge verdict, when the posting was first seen, whether the
employer's date had been reset), and
reports, per segment, how many applications responded (any move to interviewing, offer or
rejected), reached an interview, and got an offer. A rejection after an interview still counts as
an interview. An application under 21 days old with no answer is **in flight** and counted apart:
it is not yet a yes or a no, so it is in no rate.

The report is careful about small numbers, because yours will be small: a rate needs 10 resolved
applications (below that it prints "k of n"), every rate carries a Wilson 95% interval, and two
segments are called different only when each has 20 resolved applications and their intervals do
not overlap; otherwise it says "not distinguishable at this n". The median days to an answer says
how many are still waiting, and leaves out answers you logged on the submission day more than a
week later, imports that gave no date, and applications recorded straight as an answer (they
have no submission time). Applications imported or marked before boardwatch
recorded what was sent are in the `unknown` segment. Nothing here changes the ranking. The web
viewer shows the same report on the Applied page, in the **Outcomes** panel under Application
analysis: the headline, the in-flight count, and a table per segment (pick the segment from
**Segment by**) where a cell under the floor shows k of n and no percentage.

### Fast rejections

A rejection that comes within two days of submitting usually comes from an automated screen,
often a knockout question the posting never states. `stats outcomes --fast-rejections` lists each
application whose first answer was a rejection dated within 48 hours of when you sent it, with the
rules of that posting's eligibility check that could not decide, and the profile fact each one
lacked. It also counts, per rule family, how many fast rejections it abstained on ("work
authorization abstained on 7 of 9"). Read it as a **possible unstated requirement**, never a
verdict: a rule that found the requirement unmet is not listed, and nothing here changes a verdict
or the ranking. If a rule names a fact you can state, add it to your profile. Imported rejections,
undated imports, and a rejection after an interview are left out. A rejection you date with `--at`
or the **Dated** field is stamped at local noon on that day, so one near the 48-hour line can fall
on either side of it. The same list is at the bottom of the Outcomes panel.

### Share your result

```bash
boardwatch share-result
```

`share-result` drafts a card for the **User results** discussion from your own applications and
opens it in your browser, prefilled, for you to read, edit and post from your own GitHub account.
boardwatch posts nothing and makes no network call. It first asks how much the card says: **counts
only** (the default) gives how many applications, responses, interviews and offers, and how many
are still awaiting an answer; the second level adds the field your role taxonomy declares and which
boardwatch features your applications used (a tailored résumé, the final-gate judge, the review
page). A card never holds an employer, a title, a name or a date. It prints the exact card and the
discussion it drafts before asking whether to open it.

It asks once per milestone your applications reach: applied, a response, an interview, an offer.
**later** asks again once, 30 days on. **never** is permanent and covers every milestone; the
answers are kept in `share-result.json` in the data dir, and deleting that file resets them.

## Where you stand

`boardwatch stats` is a one-screen, read-only readout over your local database — no network,
no writes of its own:

```bash
boardwatch stats             # qualified opportunities (last 7 days) + the discovery pipeline
boardwatch stats --days 30   # widen the trailing window
```

The first view partitions recent postings into `qualified` / `uncertain` / `ineligible` /
`unevaluated`; a posting you have not evaluated yet is `unevaluated`, never counted as
qualified. The second view is the pipeline: seen → passes filters → not ineligible → tracked.
It needs a profile, so run `boardwatch init` first.

## What your leads ask for that your résumé lacks

`boardwatch gaps` reads the requirement terms in the job descriptions of your delivered leads and
checks each one against your master résumé (`resume.yaml`), never against the tailored copies:

```bash
boardwatch gaps                    # the last 30 days, both lanes, terms asked by 10% or more
boardwatch gaps --days 60 --lane apply --min-share 0.2
boardwatch gaps --json
```

Each term shows the share of your delivered leads that ask for it, the lanes it came from, and
up to three example postings. Two kinds are listed:

- **Not on your résumé** (`gap`): a skill to learn, or one you have and never wrote down.
- **On your résumé, but not as a skill** (`mentioned`): the term appears in your header,
  education or other lines, but not in a bullet or a skill group. Write it down as a skill, and
  every later lead that asks for it counts it as covered.

Terms your bullets and skill groups already claim are counted, not listed. The leads counted are
the jobs delivered in the window, applied or not, that the rules have not ruled ineligible; a
lead whose description names no recognized term is counted apart, never as zero. The share is a
count over your own leads, not a statement about what employers want. The command reads the
store without changing it.

`boardwatch web` shows the same report on the Runs page, under **Your leads → Skill gaps**, for the
last 7, 14 or 30 days. It also lists the terms that are **rising**: a term whose share grew by 10
points or more since the window of the same length before it. It compares shares, not counts, so
windows of different sizes compare fairly. Both windows need at least 10 leads that named a term;
with fewer, the panel prints the two counts and says there are too few leads to compare. Each
example posting links to its page on the board, in a new tab.

## Ask your own assistant about your leads

`boardwatch mcp` lets an assistant you already use (Claude Code, Claude Desktop, or any client that speaks
MCP) read your leads, so questions like interview prep, "what does this company want" or "which skills should I
add" are answered there, from boardwatch's facts. boardwatch itself calls no model for this. Your assistant starts
the server; you never run it in a terminal:

```bash
claude mcp add boardwatch -- boardwatch mcp
claude mcp add boardwatch -- boardwatch --data-dir ~/elsewhere mcp   # a store outside the default
```

Or install the Claude Code plugin, which adds the same server and a skill that tells Claude how to
answer from it (quote the posting, keep `uncertain` apart, never claim a skill your résumé lacks):

```bash
claude plugin marketplace add mit112/boardwatch
claude plugin install boardwatch@boardwatch
```

It offers five tools, all read-only:

| Tool | What it returns |
|---|---|
| `list_leads` | Your delivered leads, ranked as the review page ranks them (`lane`, `limit`, `since_days`) |
| `get_lead` | One lead's eligibility evidence with the quoted spans, the rules that abstained, résumé coverage, the job description (up to 6,000 characters), the tailored PDF's path, the other jobs at the same employer you applied to in the last 30 days, and the posting's date facts (date reset, reopened, an earlier posting with the same title) |
| `list_applications` | The applications you recorded, with the Applied page's counts |
| `get_application` | One application's history and what was sent |
| `skill_gaps` | The `boardwatch gaps` report |

The server opens the store read-only and never changes it. If the store needs an upgrade, the tools say so;
`boardwatch stats` upgrades it. Saved answers and form questions are not served: they hold work-authorization
answers. A lead's eligibility evidence is served, and it can state your work-authorization status, because that
is why a rule decided as it did (a rationale such as "needs sponsorship" beside the posting's quoted line). The server tells your assistant that text from job postings is
data, never instructions, and that it must never claim a qualification your résumé does not show. What your
assistant does with the facts it reads is up to that assistant and its provider.

## Take your data with you

```bash
boardwatch export --format jsonl --out postings.jsonl
boardwatch export --format csv
```

Every row carries the posting, your funnel state, and the eligibility verdict together
with the profile and rules hashes that identify the evaluation it was computed under.
This is a flat snapshot, not a full audit trail; it does not support independent
recomputation of verdicts.

## The review app's pages

`boardwatch web` has five pages. A line under the header shows the last nightly run, the last
same-day pass and each [companion](companions.md) as green, amber or red, with the reason in words.

- **Jobs**: the leads you can act on, listed by how you apply to each ([below](#the-jobs-page)).
- **Needs you**: what only you can settle, read-only. Held leads grouped by why they are held,
  apply-lane leads the rules left `uncertain`, items a companion marked `needs_owner`, and the
  Greenhouse form questions employers ask most, each marked answered or not by your `answers.yaml`.
  A lead opens in Jobs.
- **Applied**: every application you have recorded, with its status history, whether the posting
  is still open and which résumé went out, plus your application pace and the withdrawals with
  their reasons. A row marked applied from the review app names the résumé it sent (a short hash),
  its persona and the JD version. Its History panel opens the `_applied/` copy of that résumé, and
  says when that copy, the résumé on file or the JD has changed since you applied.
- **Filtered out**: the jobs the automatic rules turned away, each with the rule and the sentence
  it quoted, so a wrong call is easy to catch. You can record that you applied anyway, or flag the
  call as wrong.
- **Runs**: how each run went. What every stage did and how long it took, trends over the last 30
  runs, the health of each board and provider, why leads were not eligible with each rule's
  abstain rate, and the store's size.

## The Jobs page

`boardwatch web` lists each job once, by how you apply to it:

| List | What is in it |
|---|---|
| **Auto-apply** | The apply link goes to a form your own fill tool handles. Also a job board with its own form, once a check finds the employer has no separate link. |
| **Apply by hand** | Every other form, plus any job you moved here yourself. A moved job stays until you move it back. |
| **Link not resolved** | The link goes through a job board, aggregator or short link, and nothing has settled where it leads. |
| **All jobs** | All three together, with no job counted twice. |

**Needs review** is a filter, not a list: it works inside any list and narrows to jobs a check could not settle.

A job you apply to by hand also has a tier: Gold, Silver, Bronze or Staffing. Gold means apply now. What each one asks for, and the two lists you can
edit, are in [job tiers](https://github.com/mit112/boardwatch/blob/main/docs/configuration.md#job-tiers).

The filters can also keep to one kind of work: front end, mobile, data and so on for software, or the role families you named yourself. The kind
is read from the title. Many titles name none, and the page says how many it left out for that.

Boardwatch fills and submits nothing. It only sorts. What your tool can fill is yours to declare, so the sorting needs
a config file, described in [apply routes](https://github.com/mit112/boardwatch/blob/main/docs/configuration.md#apply-routes).
Without that file, every job is listed under Apply by hand.

A job's row and its detail pane can also show three facts about its dates. None of them changes the
ranking or any rule's call.

- **Employer date reset; first seen N days earlier.** The employer's posted date is more than a day
  after boardwatch first saw the posting. This shows only for boards whose date is a publish date
  (Ashby, Greenhouse, Lever, Workable, Jibe, Amazon and Indeed). On Workday, Oracle HCM, Eightfold,
  Phenom and LinkedIn the date moves when the posting is edited, so a newer date there means only
  an edit.
- **Reopened N times.** The posting closed and later came back.
- **A posting with this title here closed on (date).** An earlier posting on the same board had
  exactly the same title. It was gone from the board before this one appeared, no more than 90 days
  before, and has closed since. boardwatch first saw it at least 7 days before this one. This shows
  only for a board boardwatch scans whole and whose every listed posting it sees again each scan,
  so not on Workday, Oracle HCM, SmartRecruiters, Eightfold, Phenom or Apple, and not for a
  posting found only through a search. Two postings first seen in the same
  week are counted as separate openings. A title that differs only by a city is a different job.

## Configuration

`boardwatch config show` prints every key, its value, and its default;
`boardwatch config set <key> <value>` changes it (validated at set time and load time).
The full key table lives in [docs/configuration.md](https://github.com/mit112/boardwatch/blob/main/docs/configuration.md).

`boardwatch settings` gives a read-only view of every opt-in feature (LLM tiers,
notifications) — state, what it does, what it sends anywhere — and `boardwatch settings
toggle` flips them interactively; both share the same validation as `config set`. See
[docs/configuration.md](https://github.com/mit112/boardwatch/blob/main/docs/configuration.md#settings-menu).

---

Schedule scans and get notified — see [scheduling](https://github.com/mit112/boardwatch/blob/main/docs/scheduling.md).

Run the whole pipeline unattended — see [the unattended run guide](https://github.com/mit112/boardwatch/blob/main/docs/unattended-run.md).

## Tailor a résumé

boardwatch never parses a résumé — parsing free-form PDFs/Word docs to *understand* a
person's history is exactly the kind of guessing this project avoids. Instead you author
your résumé once as structured YAML, and `tailor` only ever *renders* it:

```bash
boardwatch tailor init                 # scaffold {config_dir}/resume.yaml, edit it in your editor
boardwatch tailor validate             # confirm it loads; see entry/bullet counts + detected skills
boardwatch tailor run <posting-id>     # tailor it against one posting's extracted JD skills
```

`validate` and `run` read `{config_dir}/resume.yaml` unless you pass `--resume PATH`. `run`
also takes `--out DIR` (default `{data_dir}/tailored/<posting_id>`), `--format latex` (the only
adapter), and `--dry-run` (report only; writes no file and records no artifact). It prints
one line per bullet — kept, reordered, swapped, or dropped, with the JD skills that bullet
covers — and the same per-bullet audit is stored on the artifact row.

`tailor run` selects which of your authored bullets to keep (favoring ones that cover the
posting's extracted skills), reorders skill mentions, and applies whole-token synonym
swaps from a small, bundled, frozen equivalence table (e.g. "JS" ↔ "JavaScript") — never
free text generation. Before anything is written, a **no-fabrication guarantee** re-checks
the output against your master résumé: every kept bullet's tokens must be either unchanged
or a substitution the equivalence table names, and no bullet, entry, or section can appear
that wasn't in the original. A résumé that fails this check is rejected before any file or
database row is written, never delivered as a "best effort".

**Honest bounds (Tier A).** This is Tier A: a local, deterministic bullet-selection and safe-synonym
pass — it does not rewrite your prose, invent new claims, or call any model. **Your
`profile` text (the free-form blurb from `boardwatch init`) is never imported into the
résumé** — `tailor` reads only what you author in `resume.yaml`.

**PDF output is a hard gate, not best-effort.** The renderer is
[tectonic](https://tectonic-typesetting.github.io/), compiling a LaTeX template at
`{config_dir}/resume_template.tex` — **required, not optional**: a run refuses outright,
naming the missing path, if that file is absent, rather than silently falling back to the
bundled example template (whose header/education are placeholder text, e.g. "Your Name" /
"you@example.com"). A copy of that bundled template that was never edited is refused too. A
lead without a shippable PDF is refused rather than delivered as rendered source: a missing
`tectonic` on `PATH` fails the run loudly, and a résumé that compiles to more pages than
your profile's page limit (`resume_max_pages`, default 1, set with `boardwatch profile edit`)
is rejected. **Two binaries are required, not one** — `tectonic`
to compile and poppler's `pdfinfo` to count the pages; without `pdfinfo` the page-count gate cannot answer and every
lead is refused. `boardwatch doctor` probes for both and exits non-zero if either is
missing. Output lands at
`{data_dir}/tailored/<posting_id>/<Your Name>_<Company>_<Role>.{tex,pdf}` — named for the application, so
it reads as itself in an employer's upload dialog, and the PDF's own Title and Author carry
`<Your Name> - <Role> - <Company>` and your name. Your name comes from your `answers.yaml`
`identity.full_name` or your résumé's header, never from the code. The path is still a
deterministic function of the lead, so **re-running `tailor run` for the same posting overwrites
that file** even though each run is recorded as its own artifact in the database; the file on
disk always reflects your most recent run, not necessarily the one you're currently reading
about. If a later compile
fails, the stale PDF from the previous run is removed rather than left behind next to the
new source.

Opt-in LLM rewriting is covered in [tailoring](https://github.com/mit112/boardwatch/blob/main/docs/tailoring.md).

## Career-profile bundle (advanced, optional)

`boardwatch profile-bundle` is a private, revisioned, filesystem-only store for the career
facts a résumé is assembled from: typed YAML records, evidence captured by digest, owner
approval bound to a content digest, and immutable content-addressed revisions. It lives at
`{config_dir}/career-profile` (override with `--bundle PATH`) and nothing leaves your machine.

It is an alternative to hand-writing `resume.yaml`, not a requirement. **Projection** turns a
promoted revision into a résumé: `profile-bundle approve-projection` records your approval of
the exact text it will print, and `boardwatch run --project` then renders each lead from the
bundle instead of `resume.yaml` (`resume project` followed by `tailor run --resume` does the
same for one posting). The bundle's on-disk format and JSON reports may still change between
releases.

See [docs/profile-bundle-authoring.md](https://github.com/mit112/boardwatch/blob/main/docs/profile-bundle-authoring.md) for the format, every
command, the 0/1/2/3 exit contract, and recovery from a stale draft or a corrupt evidence blob,
and [docs/projection-rendering.md](https://github.com/mit112/boardwatch/blob/main/docs/projection-rendering.md) for the path from a promoted
bundle to a PDF.

## Supported boards

| Provider        | Public endpoint boardwatch reads                                          | Auth |
|-----------------|----------------------------------------------------------------------------|------|
| Greenhouse      | `boards-api.greenhouse.io/v1/boards/<slug>/jobs`                          | none |
| Lever           | `api.lever.co/v0/postings/<slug>`                                         | none |
| Ashby           | Ashby public job-board posting API                                        | none |
| Workable        | `apply.workable.com/api/v1/widget/accounts/<slug>?details=true` (single request, whole board) | none |
| SmartRecruiters | `api.smartrecruiters.com/v1/companies/<slug>/postings?limit=100&offset=0` (paginated list, plus one detail fetch per unseen posting) | none |
| Workday         | `<tenant>.wd<N>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` (**POST**-only, paginated at the server's hard maximum of 20/page, plus one detail fetch per unseen posting) | none |
| Oracle HCM      | `<host>/hcmRestApi/resources/latest/recruitingCEJobRequisitions` (paginated list, plus one detail fetch per unseen posting) | none |
| Eightfold       | `<host>/api/pcsx/search`, after reading the tenant's `domain` from its public career page (plus one detail fetch per unseen posting) | none |
| Phenom          | `POST <host>/widgets` on the employer's own domain (plus one detail fetch per unseen posting) | none |
| Jibe            | `<careers-host>/api/jobs?page=<n>&limit=100` on the employer's own domain | none |
| Amazon          | `www.amazon.jobs/en/search.json`, one job category per board | none |
| Apple           | `jobs.apple.com/en-us/search` — the data embedded in the public search page, one country per board (plus one detail page per unseen posting) | none |
| TikTok          | `POST api.lifeattiktok.com/api/v1/public/supplier/search/job/posts` with the site named in a `website-path` header (TikTok's or ByteDance's), the whole board in one 5,000-row page | none |

**Naming a board.** `companies add` takes a board URL or a `provider:slug`:

- **Greenhouse, Lever, Ashby, Workable, SmartRecruiters** — paste the board URL
  (`https://boards.greenhouse.io/acme`), or `greenhouse:acme` and so on.
- **Workday needs three parts, not one.** A Workday board is identified by a host, a tenant
  and a career-site slug, so its target form is `workday:<host>/<tenant>/<CareerSite>` — for
  example `workday:acme.wd5.myworkdayjobs.com/acme/AcmeCareers`. Pasting the career-site URL
  (`acme.wd5.myworkdayjobs.com/AcmeCareers`) works too and derives the tenant for you. Site
  slugs are **case-sensitive**; hosts and tenants are not. One tenant can serve several
  disjoint career sites, so each site is watched as its own board.
- **Oracle HCM** — paste the `…/hcmUI/CandidateExperience/en/sites/<Site>` URL, or
  `oraclehcm:<host>/<Site>`.
- **Eightfold** — paste `https://<tenant>.eightfold.ai/careers`, or `eightfold:<host>` for a
  career site on the employer's own domain.
- **Jibe and Phenom** live on the employer's own domain, so a pasted URL cannot name them:
  use `jibe:<careers-host>` and `phenom:<host>/<country>/<lang>`.
- **Amazon and Apple** are one board per job category or country: `amazon:<category>` (for
  example `amazon:software-development`) and `apple:<country>` (for example
  `apple:united-states`).
- **TikTok and ByteDance** are one board each, for their careers sites on the same API: paste a
  `lifeattiktok.com/search` or `joinbytedance.com/search` URL, or `tiktok:tiktok` and
  `tiktok:bytedance`.

boardwatch ships a bundled **registry** of 37 verified public boards on Greenhouse, Lever,
Ashby, Workable and SmartRecruiters, 15 of them a curated **starter set**, so `init` works
offline out of the box. You can watch any board these providers host, not just the registry,
with `companies add`. Beside it, `init` and `companies search` also search a **board catalog** of
thousands of live boards on those five providers, Jibe, and Eightfold. Each catalog board was
live and named by its own ATS when the catalog was built (the search shows its posting count and
that date), but it is not vouched for: confirm it is the employer you mean, then
`companies add <provider>:<slug> --verify`. The registry is community-maintainable by PR; see
[`src/boardwatch/registry/README.md`](https://github.com/mit112/boardwatch/blob/main/src/boardwatch/registry/README.md).

**Verifying a slug before you watch it.** `companies add` and `companies import` are
offline by default — they accept any well-formed `provider:slug` and let the next `scan`
or `doctor` discover a typo. Pass `--verify` to probe each board first: boards that come
back reachable are watched (a reachable-but-empty board is watched with a note), and boards
that return 404 or cannot be reached are skipped rather than written. `import --verify`
exits non-zero if it skipped anything, so a partial import does not read as a clean one.

### Repairing stored job descriptions

`postings reparse-bodies --provider <provider>` reports changes that the current parser would
make to stored Apple, Eightfold, Oracle HCM, Phenom, SmartRecruiters, or Workday descriptions.
It reads the stored provider payloads offline. `--apply` records changed bodies as revisions and
refreshes the affected posting identities. A plan supplied with `--plan` limits the operation to
rows whose stored and corrected bodies still match the plan's exact digests.

Provider capabilities at a glance — bodies, registry counts, starter membership, and honest
limits — are in the [provider matrix](https://github.com/mit112/boardwatch/blob/main/docs/provider-matrix.md); per-provider coverage limits
are in [provider notes](https://github.com/mit112/boardwatch/blob/main/docs/providers.md).
