# Run the full daily pipeline unattended

`scan` only fetches boards. The full daily job is **`boardwatch run`**: one command that
scans, evaluates eligibility, ranks, and tailors a résumé for the top leads, attributing every
row it writes to a single `runs` entry and dropping a `morning-<run_id>.{json,md}` report
beside the day's output. This is the command to schedule for an unattended daily driver.

Schedule it exactly like `scan` (see [scheduling](scheduling.md)) — same cron, launchd, and systemd mechanics — with the
command swapped from `scan` to `run` and its own log file. A macOS launchd example:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key>
    <string>com.boardwatch.run</string>
    <key>ProgramArguments</key>
    <array>
      <string>/absolute/path/to/boardwatch</string>
      <string>run</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
      <key>Hour</key><integer>8</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string><home>/Library/Logs/boardwatch-run.log</string>
    <key>StandardErrorPath</key>
    <string><home>/Library/Logs/boardwatch-run.log</string>
  </dict>
</plist>
```

Save it as `~/Library/LaunchAgents/com.boardwatch.run.plist`, then load it the same way:

```console
$ launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.boardwatch.run.plist
$ launchctl print "gui/$(id -u)/com.boardwatch.run"
```

What to expect from an unattended run:

- **It exits 0 unless something is genuinely fatal.** An unreachable board or an un-tailorable
  lead is a normal partial day, not a failure — so a non-zero exit is worth alerting on. A
  steady-state day where every eligible posting was already handled can legitimately exit 0 with
  no new leads; the zero-output guard fails a run only when it produced nothing it provably
  should have.
- **It makes no LLM calls by default.** Tier B rewording is not part of `run` at all. The one
  model call a run can make is the final-eligibility gate, off until you arm `gate.enabled`;
  armed, each run calls your local `claude` CLI and spends that account's usage (see
  [configuration](configuration.md#gate) and [SECURITY.md](../SECURITY.md)).
- **What it leaves behind** is the delivery queue (`~/boardwatch-queue/`, one folder per lead)
  and a dated folder under `--out` (`~/boardwatch-applications/<date>/`) holding the render
  folders and the `morning-<run_id>`/`funnel-<run_id>` reports. Review the leads with
  `boardwatch web`.
- **The first scheduled run migrates the store to head** before doing anything, so any pending
  schema repair is applied automatically.
- **Repeated dead-board alerts are grouped.** A board that returns 404 on this scan and its
  previous two pipeline scans loses its individual error entry. One alert names the first ten
  boards and counts the rest; the funnel lists all of them. Boards dead for only one or two
  scans still get individual alerts. A successful scan resets the count. Lane captures and
  standalone `scan` commands, including `--company` and `--provider` scans, neither count nor
  reset it. Timeouts, 405s and other errors keep their individual alerts. Failed-board counts
  stay the same. Old scan history has no typed dead signal, so the three-scan count starts after
  this upgrade.
- **Following an ATS move is opt-in.** Run `boardwatch config set follow_board_moves true` to
  enable it. At the end of a run's scan-driven work, each board dead for three scans is unwatched
  if the same handle is already watched on another provider. Otherwise, the run probes that
  handle on Greenhouse, Lever, Ashby and Workable, excluding the old provider. An OK target is
  watched with the old display name, then the old board is unwatched.
  There are at most four candidate checks per dead board. If any candidate check errors, that
  board's watches stay as they were and one alert explains why. A dead or empty target is not
  a match. Each completed move or unwatch appears once in the morning report and funnel with
  an exact undo command, including the data directory. Old postings stay in the store for the
  existing death sweep; unwatching does not close them. With the setting off there are no move
  probes or watch changes, and the funnel still lists the dead boards. `--no-scan` never follows
  moves. `doctor` continues to suggest moves without changing watches.
- **Liveness checking is on by default** — each run re-fetches shortlisted postings and withholds
  any that answers 404/410; pass `--no-check-liveness` to skip those per-posting re-fetches. Pass
  **`--project`** to render each lead from the career-profile bundle's projection instead of the
  authored résumé; this needs a **current projection approval** (`profile-bundle
  approve-projection`), and without one the run refuses rather than silently falling back.
- **The death-probe sweep refuses work out loud, and the refusal is the knob.** Each run prints
  `death probe: <attempted> of <due> due probed, … (<refused> refused by budget)` and a second
  `death probe listings:` line for the ATS list-API half; the same numbers are on the
  `death_probe` stage of `morning-<run_id>.{json,md}`. `refused by budget` is **not** an error —
  it is the part of the never-enumerated class this run did not reach, and it will be large,
  because that class runs to five figures while `death_probe_budget` defaults to 50 probes
  (~0.97 s each) and `death_probe_company_budget` to 100 board GETs. Read it against the leads
  standing in your queue rather than against `due`: the sweep probes a posting carrying a
  standing lead **first**, so the first rows the budget buys are the ones whose death you would
  otherwise walk into on the apply list. Up to a fifth of `death_probe_budget` is set aside for
  postings never probed that no standing lead holds, and the rest goes to standing leads first.
  Size the budget so that four fifths of it is at least as large as your standing-lead count, in
  `config.toml`:

  ```toml
  death_probe_budget = 400
  death_probe_company_budget = 150
  ```

  Above that, the remaining `refused by budget` is ordinary backlog and costs you nothing today.
  `0` disarms a half while still reporting its whole due population as refused, so a disarmed
  sweep can never be misread as a corpus with nothing dead in it. Do not leave the listing half at
  `0` for long: a dead Ashby or Greenhouse page answers 200, so the URL half reads it as alive, and
  for unwatched companies on those boards the listing half is the only thing that can close it.
- **A watched board that has gone empty drains after 14 nights.** When a board answers `complete`
  with no postings while the store still holds open ones, the scan refuses to treat that as a
  closure (a degraded provider and a renamed board look the same), and the run log lists the board
  under `! N empty-complete guarded`. If the same board is refused on 14 distinct nights running,
  its open postings join the death-probe sweep: each is asked through its own page, and closes only
  after two answers of "gone" at least `death_probe_ttl_hours` apart. Nothing closes because time
  passed, and the board stays watched, so a board that lists again resumes normal counting. A
  `drain:` line under the guarded line says how many boards are past 14 nights, how many open rows
  were handed over, how many were asked and closed, and how many sit on Ashby or Greenhouse, whose
  dead pages answer 200, so they stay open and are only counted. Up to a tenth of
  `death_probe_budget` is set aside for these rows, taken from the standing leads' share only while
  such rows exist. The count starts at the first guarded scan after you upgrade, so the first
  drain is 14 nights later.
- **The delivery queue's root can be overridden with `--queue-root PATH`**, the same option `web`
  takes; omit it and the queue defaults to `~/boardwatch-queue`. If `BOARDWATCH_DATA_DIR` is set
  (rather than `--data-dir`) and `--queue-root` is not, `run` refuses instead of reconciling the
  real queue against whatever store the environment variable points at — pass `--queue-root` to
  point both at the same scratch location, or unset the variable to use the real store and its
  real queue together.

**Alerting when a run never happens.** launchd, cron, and systemd timers share one blind spot:
if the machine is off or asleep across the whole scheduled window, the job simply never runs —
and nothing *on* the machine can notice a run that did not occur. To close that, a successful
`run` pings a heartbeat URL (a "dead-man's-switch"), read only from the environment:

```bash
export BOARDWATCH_HEARTBEAT_URL=https://hc-ping.com/<your-check-uuid>
```

Point it at a free cron-monitor (e.g. healthchecks.io, Cronitor) whose check is set to your
schedule plus a grace window, and have that service email or message you when a ping does not
arrive. The ping fires **only on a clean run**, so a run that failed, crashed, or never started
all leave the monitor silent and it alerts — the failure mode a local check can't see. It is
presence-gated (unset ⇒ no ping) and, like the webhook URL, the value is a secret read from the
environment, never `config.toml`; put it in the agent's `EnvironmentVariables` alongside `PATH`.

**Alerting when a run succeeds but degrades.** The heartbeat cannot see a run that finished while
raising alerts — it still pings. Set `BOARDWATCH_ALERT_URL` too and each such run POSTs its
end-of-run alerts there (never the routine per-board or per-lead errors a normal run also
logs); a healthchecks.io `/fail` URL for the same check turns silence-watching into
degradation-watching as well. Presence-gated, and a failed post never fails the run.

Everything the `scan` schedule notes — environment variables, running as the same user that ran
`init`, and running the command once by hand first — applies here too. See
[scheduling](scheduling.md) for those mechanics.
## Deliver newly found jobs during the day

Keep the full nightly run. For an extra pass around 10:00 and 16:00, run these commands in order:

```sh
boardwatch scan --provider greenhouse --provider ashby --provider lever --provider workable
boardwatch run --no-scan --project --top 40 --fresh-hours 8
```

`scan --provider` can be repeated. It scans the union once under one run row; boards outside that
union keep their absence counts. A single `--provider` works as before.

`--fresh-hours` takes an integer of at least 1 and requires `--no-scan`. It uses when boardwatch
first found a posting, including the cutoff, rather than its publication date or latest revision.
The filter runs before ranking and the slate limit. It covers recent postings from any source,
not just the providers named by the preceding scan. Already handled jobs stay suppressed.

A fresh pass keeps eligibility, shortlist liveness, the gate on its slate, tailoring, queue sync,
and the funnel and morning files. It skips lane discovery, the death sweep, standing-queue gate
refresh, gate backlog, and the application-form sweep, which covers the standing queue. Skipped
work is unmeasured, not zero. Nightly volume and history alarms do not run; faults on the fresh
slate still reach the usual alerts. With no fresh open postings, it prints `no fresh postings`
and exits 0. It never sends the success heartbeat, even if `BOARDWATCH_HEARTBEAT_URL` is set.

`--project` still needs an approved career-profile bundle when there are postings to process.
Leave it out to use the authored résumé. Omitting `--fresh-hours` keeps the full run behavior.

### Hear about gold jobs the day they are posted

The providers above are quick to scan, but large employers mostly use others. `scan --top-employers`
asks only the boards of the employers the gold tier counts as top (100 computing visa filings, or your
own list in `job-tiers.toml`), whatever the provider, and `notify --gold` then sends one desktop message
for each gold job it has not told you of before:

```sh
boardwatch config set notify.desktop_enabled true   # once
boardwatch scan --top-employers
boardwatch run --no-scan --project --top 40 --fresh-hours 8
boardwatch notify --gold
```

The first `notify --gold` sends nothing and takes the gold jobs already on the list as known. Run the
three a few times a day, not every hour: with 400 such boards one pass was about 10,000 requests.
`--top-employers` cannot be combined with `--provider` or `--company`.

For launchd, put the pair in an executable local wrapper so delivery starts only after the scan
succeeds. Use the same account, config, data and queue as the nightly job:

```sh
#!/bin/sh
set -eu
BW=/absolute/path/to/boardwatch
"$BW" scan --provider greenhouse --provider ashby --provider lever --provider workable
exec "$BW" run --no-scan --project --top 40 --fresh-hours 8
```

Use a separate launchd job based on the example above, with label `com.boardwatch.intraday`, its
own log, and `ProgramArguments` pointing to the wrapper. Replace `StartCalendarInterval` with:

```xml
<key>StartCalendarInterval</key>
<array>
  <dict><key>Hour</key><integer>10</integer><key>Minute</key><integer>0</integer></dict>
  <dict><key>Hour</key><integer>16</integer><key>Minute</key><integer>0</integer></dict>
</array>
```
