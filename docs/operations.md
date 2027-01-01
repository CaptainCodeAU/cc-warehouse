# Operations

What actually runs, on a schedule or at every Claude Code session, on the machine this
warehouse lives on. Written 2026-09-01 after a session had to rediscover all
of this from scratch by reading launchd plists and hook scripts one at a time. Every fact
below was verified directly (read the plist, read the script, ran `launchctl list`) on
2026-09-01, not inferred from a docstring.

## Scheduled jobs (launchd)

Eight jobs, all under `~/Library/LaunchAgents/`, all currently loaded
(`launchctl list | grep captaincode`). Another entry there,
`com.captaincodeau.hermes-o-backup-pull`, is unrelated to this project.

Since 2026-10-10 the `ccw-*` job files there (five now) are SYMLINKS into
`~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/` (the private repo
`CaptainCodeAU/cc-warehouse-isolinear`), where the real files live with history; edit
them there (its `README.md` says how to reload). Their logs moved the same day from
`~/.claude/logs/` to `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/`, committed in that repo. The old lines at the top of each
log carry no timestamps; since W-20261010-A12 every run ends with one dated line,
`3:51 AM Sun 11 Oct: sweep: ..., took 2 h 4 min`, printed even under `--quiet`.
The record tools read is `~/cc-warehouse-data/logs/capture.jsonl`: each of the three jobs
writes a `<verb>-started` line before any work and a summary with `elapsed_ms` and its
work counts after (`sweep: N items, ...`, `repair-summary`, `archive: ...`), so a run that
died shows as a start with no summary after it. `launchctl print gui/$(id -u)/<label>`
names each job's log as its `stdout path`.

| Job | Schedule | Command | Log |
|---|---|---|---|
| `com.captaincodeau.ccw-sweep` | daily 02:00 (was 12:30 until 2026-09-30); no scheduled wake, so on a sleeping Mac it runs at the first wake after 02:00 | `ccw sweep --quiet` | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-sweep.log` |
| `com.captaincodeau.ccw-ended` | hourly, minute 25 (since 2026-12-28, #12822) | `ccw sweep --ended --quiet`: saves, with pages, each session idle for 30 minutes that ended without its hook, which is what closing a tab does | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-ended.log` |
| `com.captaincodeau.ccw-repair` | daily 15:30 (was 12:45 until 2026-09-29, ticket 44) | `ccw repair --quiet` | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-repair.log` |
| `com.captaincodeau.ccw-archive` | weekly, Sunday 05:00 (was 03:00 until 2026-09-30, moved clear of the 02:00 sweep) | `ccw archive --to /Volumes/mac/cc-warehouse-archive --marked` (`--marked` since 2026-12-25, #11481). The full check (`--verify`) ran here from 2026-11-28 to 2026-12-27; since 2026-12-28 a server does it each Monday 09:30 from a read-only snapshot of the same archive (#11540), and a watch on the server alerts when it fails or is missed | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-archive.log` |
| `com.captaincodeau.ccw-catalog-copy` | daily 01:30 (since 2026-11-28, Gavin's cc-warehouse Q3: A) | `sqlite3 .backup` of `~/cc-warehouse-data/catalog.sqlite` into `~/Library/Caches/cc-warehouse/catalog-copy.sqlite` (overwritten each night), `PRAGMA integrity_check`, copy to `<archive>/_catalog-backup.sqlite.tmp`, sha256 compared, then renamed to `_catalog-backup.sqlite`, all three in ccw's own Python (since 2026-11-29: under launchd macOS refuses `/bin/cp` and `touch` on the share, which failed the first scheduled run); refuses without `_archive-root.json`. Any failure logs one line and adds a bug record in cc-warehouse, so the next session sees it. Keeps the path aliases that `ccw reindex` cannot rebuild inside the share's host backup (#8531). 24 s on 2026-11-28 | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-catalog-copy.log` |
| `com.captaincodeau.ccw-send` | when a sweep ends (`WatchPaths` on `~/cc-warehouse-data/heartbeat.json`), and daily 09:05 (since 2027-01-01, #11540) | `ccw send`: sends what is new to the server and asks for its receipt; a day counts toward the move only with a whole send that began after the sweep ended, and 09:05 serves a sweep that ends inside the 05:00 to 09:00 quiet time | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-send.log` |
| `com.captaincodeau.ccw-send-all` | weekly, Wednesday 22:30 (since 2027-01-01, #11540) | `ccw send --all`: reads and lists every file, not only new ones; 54 min on 2026-12-31 | `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/ccw-send-all.log` |
| `com.captaincodeau.ccstats-dashboard` | daily 13:00 | `.venv/bin/python3 tools/ccstats/refresh.py --quiet` | `~/.claude/logs/ccstats-dashboard.log` |

Notes:

- **Every job runs under `/usr/bin/caffeinate -i -s` since 2026-11-28** (record #1698):
  the plist's `ProgramArguments` start with it, and the commands above follow it.
  It keeps the Mac awake only while the job runs, and passes the job's exit code on.
  It does not wake the Mac to start a job. Why: on 2026-11-28 the Mac slept 149 times
  during the sweep, which crept forward in short dark wakes and ran 15 hours or more
  (`pmset -g log`), and a sweep that sleeps mid-read is the likely source of its
  occasional `Errno 22` line.
- **Sweep moved to 02:00 and the archive to Sunday 05:00 on 2026-09-30**, operator's
  choice, dated `.bak` beside each plist. The operator chose NO scheduled wake
  (`pmset`), so `StartCalendarInterval` fires at the first wake after 02:00 when the
  Mac was asleep; this Mac idle-sleeps after 1 minute (`pmset -g custom`, verified
  2026-09-30), so the "02:00" sweep usually runs when the Mac is first opened. On a
  Sunday both jobs are then overdue at the same wake and start together; the batch
  locks refuse rather than wait, so one may exit without running (W-20260930-A29,
  to be checked on the first Sunday).
- **Never reload (`launchctl bootout`/`bootstrap`) a job while it is running**: it ends
  the running process. The 2026-09-29 12:30 sweep logged items until 12:49 and never
  wrote its `sweep:` summary line; all three plists were reloaded at 13:57 that day,
  inside its expected 2 to 2.5 hour run. Inferred, not proven, because a killed sweep
  left no trace. Since W-20260930-A28 a sweep writes a `sweep started (pid N)` line to
  `capture.jsonl` before it works, and `ccw doctor`'s never-blocking `sweep` line reports
  a start with no run summary after it whose process is gone; this reaches the scheduled
  job only after the next frozen reinstall. Check `launchctl print gui/$(id -u)/<label>`
  shows `state = not running` first.
- **`ccw-repair` runs 15 minutes after `ccw-sweep` on purpose**, so the two never contend
  for the same catalog lock (`locks/sweep` and `locks/build` are separate locks, but
  running them back to back rather than concurrently was the simpler choice made when
  `ccw-repair` was added).
  **THAT PREMISE IS FALSE BY MEASUREMENT (ticket 44, 2026-09-28).** From
  `~/cc-warehouse-data/logs/capture.jsonl`, the daily sweep runs 34 to 41 minutes on local
  disk and ends between 13:00 and 13:11, so the 12:45 repair fires INSIDE the sweep's
  window every day, and so does the 13:00 dashboard. The folders repair "fixes" are most
  likely ones the sweep stored minutes earlier and had not yet rendered. On the network
  share the sweep was expected to take 2 to 2.5 hours (ticket 44). **Measured 2026-12-25: 9 h 20 min**
  for 8,508 items, before #8759's fixes; **2026-12-26, the first run with them: 4 h 38 min**
  for 7,653 items, 0 failed, ended 06:38. So a 02:00 sweep is still running at 05:00 on a Sunday. Moving the repair job past the sweep's real end is a plist edit outside this
  repo; MOVED to 15:30 on 2026-09-29 with the operator's word (dated `.bak` beside the plist).
- **`ccw-repair` is the only DAILY sha256 integrity check, since 2026-09-29
  (W-20260929-A74).** `ccw doctor` at SessionStart now checks presence and size only
  (see "What doctor's `desync` line checks" below); repair's scan of the same 25 folders
  still reads and hashes every recorded file. Measured 2026-09-29 on the share: 7 s with
  a warm cache; the same scan cold measured 16 to 44 s when doctor still ran it. launchd
  sets no timeout on this job, so that fits its slot. Since W-20260929-A82 it
  re-renders only what ccw can explain, restores a changed copy from its original in
  `~/.claude` when that original still matches, and otherwise holds the folder
  untouched and counts it; see "What repair does with what it finds" below. **Its exit
  code is 1 only when repair itself failed** (a render failed, a catalog row is
  missing); a held folder exits 0 and is counted in a `repair-summary` line instead.
- Sweep, repair and ccstats-dashboard use `--quiet`; `ccw-archive` relies on `ccw archive`'s own default output.
  For the three `ccw` jobs, since W-20261010-A12 every run ends with **one dated line**
  (a run that worked, a refusal, or a Python crash alike), so a run with no new line was
  killed or never started; `ccw doctor`'s `sweep`, `repair` and `archive` lines say which.
  ccstats-dashboard keeps the older convention: `--quiet` means no stdout on success, so
  its empty log is the healthy state. Check `launchctl list` for a job's last exit status
  (the number after the PID column; `0` is success) rather than trusting a log alone.
- `ccw-archive` rebuilds the archive tree incrementally. It no longer checks the tree: the
  server's weekly run of `ccw archive --to <dir> --verify` (which writes nothing) took that
  over on 2026-12-28, once its first run by itself agreed with this Mac's last one (0
  problems on both; the server's 6 extra folders were the 6 sessions saved in between).
  What that check proves, and what it does not (it never compares the archive with the
  local catalog or vault): `docs/archive-verify.md`.
- **`ccstats-dashboard` is not part of `ccw` and does not touch the warehouse.** Its
  day to day commands are collected in `tools/ccstats/CHEATSHEET.md`, beside the script. It runs
  `tools/ccstats/refresh.py` (added 2026-09-04), which calls `collect.py`, then
  `dashboard.py` to rebuild `~/.cc-warehouse/stats/claude-code-dashboard-live.html` and
  `dashboard-data.json` beside it, then `export.py` for `stats-facts.json`, then
  `review.py --new` (advisory: it cannot fail the run, and is deliberately never given
  `--record`, so an unwatched dialog cannot acknowledge a warning on the operator's
  behalf). (Both JSON files
  added 2026-09-05, so a program other than a browser can render the same run's numbers; the
  payload file is the page's OWN embedded string, so the two cannot disagree). The payload
  is whole, because the page's own date pickers and tick boxes need it to be; the facts card
  is narrowed to the `since` and project lists saved in `dashboard-defaults.json`, because
  whatever renders it has no controls. Both carry a machine-comparable `scope` object saying
  which they are. All three
  children only READ `~/.claude/projects` and the configured `archive_root`
  (`/Volumes/mac/cc-warehouse-archive` since ticket 44; no fallback, they stop if config
  sets none); every write lands
  under `~/.cc-warehouse/stats`, and `common.resolve_out` refuses an output root inside the
  repo, `~/.claude`, the archive or the warehouse data root. It passes no project
  include/exclude flags on purpose - `dashboard.py` reads the saved
  `dashboard-defaults.json` itself, so the scheduled page and a `/dashboard` page cannot
  drift apart. Scheduled at 13:00, originally so it followed the 12:30 sweep and the
  12:45 `ccw-repair` and a sweep's fresh captures were already rendered before the stats
  scan read them; repair moved to 15:30 on 2026-09-29 and the sweep to 02:00 on
  2026-09-30, so today it follows the sweep only when the Mac woke before 13:00. **It is the only one of these jobs
  that announces itself**: every completion opens a macOS dialog box naming the program
  that ran and the full path of the page it wrote, because a `launchd` job leaves no trace
  on screen and this one's healthy log is deliberately empty, so the box is the only way to
  tell "ran fine" from "never fired". It carries `Open page`,
  `Show page folder`, `Show script` and `Close`; a run that wrote no page drops the two page
  buttons. A box rather than a notification banner was the operator's explicit call on
  2026-09-04. It stays until it is closed (his word, 2026-12-25): it runs in a process of its
  own, so the job never waits for a click, and the next day's box closes it. A box that cannot
  appear only writes a line to the log rather than failing the job. `--no-notify` suppresses it for a hand run. Measured runtime 2026-09-04 on a
  10,148 session corpus: 12 seconds. Measured again 2026-12-18 on 46,118 sessions, most read over the network share: 4,277 seconds (about 71 minutes) in `collect.py` alone, on a heavily loaded Mac. The box's "Projects you have not sorted yet" list is `review.py --new`: every project in neither `keep` nor `exclude`, shown again every day until it is ruled on. The interactive `/dashboard` command still exists for
  editing the exclude list and for serving the page over loopback; the scheduled job
  replaces only the rebuild half of it.
- To run any of these manually right now: `launchctl kickstart -p gui/$(id -u)/<label>`.
  The job files carry no comments: why each one exists is in the table above.
- `ccw sweep`, when it captures anything, also calls `build.build()` at the end of its own
  run (see `cli.py::_run_sweep`) - this is what actually renders a session that only
  `ccw sweep` (not the live SessionEnd hook) captured. `ccw-sweep.log` therefore reports
  BOTH capture failures and render (build) failures under one job.
- dotfiles' `transcript-compress` packs old transcripts to `<id>.jsonl.zst` in place, and `ccw`
  cannot read those. A sweep skips them, files their side files all the same (#13002), and since
  2026-12-25 no longer counts one packed while it runs as a failure. The 1,259 "failed" of the
  sweep that ended 2026-12-25 were that, 1,030 files with none missing.

## Hooks that fire on every Claude Code session

Two independent mechanisms, registered in two different places, both on this machine
specifically (not something `cc-warehouse` the package controls):

**Global, every project** - `~/.claude/settings.json`'s own `SessionStart` array includes:
```
test -x "$HOME/.local/bin/ccw-watch" && "$HOME/.local/bin/ccw-watch" || true

Also at SessionStart, since 2026-09-28 and outside this repo: this repository is on the
machine's `ci-watch` watchlist (the operator ran `ci-watch --add .` by hand), so the start
card shows the last CI result for `cc-warehouse master`. `ci-watch` lives in the dotfiles
repo; nothing here configures it.
```
`ccw-watch` is NOT part of this repo. It is a bash script in a different repo entirely,
`fifty-shades-of-dotfiles`, tracked under that repo's own `home` subtree (which mirrors a
home directory layout for symlinking) at `.local/bin/ccw-watch`, and symlinked into place at
`~/.local/bin/ccw-watch`. See "The two consumers of `ccw doctor`" below for what it does.

**This repo's own plugin** - `plugins/cc-capture/hooks/hooks.json` (installed as the
`cc-capture@cc-warehouse` plugin, confirmed enabled in `~/.claude/settings.json`'s
`enabledPlugins`) registers:
- `SessionEnd` -> `ccw-hook.py` (the actual capture). Since W-20261001-A65 the hook
  itself only logs `dispatched` and `started` and starts a copy of itself with `--run`
  in a new session; that detached runner runs `ccw hook` (which writes the session's
  JSONL, then spawns the detached render child - SPEC section 2.5/5) and logs the
  outcome.
- `SessionStart` -> `ccw-freshness-check.py` (ticket 24.7). See below.

Neither hook is visible by grepping `~/.claude/settings.json` alone for `ccw` - the
SessionEnd/SessionStart wiring for THIS repo's own hooks lives in the plugin's own
`hooks.json`, not in `settings.json`. `settings.json` is where `ccw-watch` (an unrelated,
externally-owned script) happens to be wired instead. Checking only one of these two
files gives an incomplete picture either way.

### What a session's end also starts: the send to the server (#11540, since 2026-12-31)

With a `[send]` table in config.toml, the capture hook starts `ccw send --after-session` as a
detached child, which copies what is new to the server's drop folder. The capture never waits
for it, and nothing goes between 05:00 and 09:00. It sends nothing until one `ccw send --all`
has had a yes; here that was the first full send, 2026-12-31 18:11 (86,489 files). `ccw doctor`
has a `send` line for it. Since 2027-01-01 two scheduled jobs send too, one when the sweep
ends and one weekly: see the table above.

### A machine that only sends (`send_only`, #11540; not switched on yet)

With `send_only = true` in config.toml the hook starts the send and does nothing else, and the
server's archive is the one that counts. What changes on this machine:

- **The hook's outcome** is `ok: its send has started`, or `error: ...` when the send could not
  start, the file is missing, or the session is in a folder that is not sent.
- **`ccw-sweep`, `ccw-ended`, `ccw-repair` and `ccw-archive`** may stay loaded: each ends with
  one line, `skipped: this machine only sends`, and exit 0.
- **`ccw doctor`** judges the sends (36 hours at most since a yes) and asks nobody. `Uncaptured:
  N session(s)` is then the sessions the server has not confirmed yet, never a failure. `ccw
  health` asks the server about its archive.
- **Before the switch,** the last `repair-summary` line in `logs/capture.jsonl` must say
  `open_refusals: 0`. No repair writes a new one after it, so the session-start check would
  repeat an old refusal for good.
- **`ccw holds`**, which `transcript-compress` asks before it packs, reads `[ask].view`. Not
  mounted: exit 2, and nothing is packed.
- **`heartbeat.json`** is written by a daily send that got its yes, at most every 12 hours. The
  limit matters: `ccw-send` starts when that file changes, so a write after each yes would
  start it for ever. It no longer means that a sweep ended here.

- **The statistics page** (`ccstats-dashboard`) reads the server's archive at `[ask].view`. Not
  mounted: the run fails, the page keeps its last numbers and the box says STALE. It finds the
  files in `_session-files.json`, below.

**The list of session files, on the server.** `ccw list` writes `_session-files.json` beside
`_heartbeat.json`: each session file's path, size and time. Run it in the sweep's unit after a
sweep that ended well, and ignore its exit code: 0 written, 1 not written (the last list
stays), 2 no proven archive. It takes no lock. A list over 36 hours old is not used; the counter
then looks into every folder, which takes about an hour, and the box says so and why. The first
run after the switch reads again each file the server wrote itself, since its time differs from
this machine's copy: 192 files, 0.75 GB, on 2027-01-01, and about as many more for each night
until the switch.

**The way back:** take out `send_only` and the `[ask]` table, run `ccw sweep`, then `ccw doctor`.
Doctor FAILs `overdue` until that sweep has run, and is right to. A session packed since the
switch cannot be read by a sweep here, so leave packing off while the way back may be needed.

### Picking up a change to the plugin's hooks

The hooks run from a CACHED COPY, not from this checkout:
`~/.claude/plugins/installed_plugins.json` points `cc-capture@cc-warehouse` at
`~/.claude/plugins/cache/cc-warehouse/cc-capture/<gitsha>/`, built from a clone of the GitHub
remote (the marketplace source in `~/.claude/plugins/known_marketplaces.json`). The version
string IS the commit hash. So neither a local commit nor `uv_tool_reinstall_current_project`
changes what runs; and `claude plugin update` reports "already at the latest version",
truthfully and uselessly, until the commit is on GitHub (harness/HANDOFFS.md records the
first time that caught a session). In order, from any directory:

1. Merge to `master` and push it to GitHub.
2. Refresh the marketplace clone:
   ```
   claude plugin marketplace update cc-warehouse
   ```
3. Update the plugin. Read what it shows before accepting; do not add `-y`, which accepts
   whatever install command the marketplace declares (docs/agent-setup-contract.md, step 3):
   ```
   claude plugin update cc-capture@cc-warehouse
   ```
4. Run `uv run python3 tools/live_plugin_check.py` in the repo: "same as the repo" means the
   live copy holds every file as it is here (`/wrap-up` runs it too).
5. Verify by what EXECUTES, not by what was pushed: the registry must name the new hash, and
   the cached file must carry the change. For the 2026-09-29 background check, for example:
   ```
   grep -c '"async": true' ~/.claude/plugins/cache/cc-warehouse/cc-capture/*/hooks/hooks.json
   ```
   The newest `<gitsha>` directory must print 1 (an older one printing 0 is the control).
5. Start a NEW session. A session resolves its plugin path at start, so sessions already
   running keep the old hooks until they end.

`ccw` itself is a separate frozen install (CLAUDE.md, "`ccw` IS INSTALLED AS A FROZEN
SNAPSHOT"). A change under `src/` needs that reinstall; a change under `plugins/` needs the
steps above; a change to both needs both, and ccw-hook.py's "DEPLOY-ORDER SAFETY" note says
which goes first.

No crontab entries exist for this user (`crontab -l` -> "no crontab").

### Batch locks, and reinstalling `ccw` across the lock change (W-20260929-A84)

Every batch (`sweep`, `build`, `import`, `migrate`, `relocate`, the archive build) and every
capture (`capture-<sha>`) takes a lock under `<root>/locks/`, which is on local disk. Since
2026-09-29 the lock is a kernel `flock` held on that file for the job's whole life: the
operating system drops it the moment the job ends, however it ends (finished, crashed,
SIGKILL, a reboot). No PID is trusted and no age guessed, so a dead job's PID being reused by
another process can no longer keep a lock "held" forever. The file exists only while it is
held (release removes it while still holding it) and its mtime is the moment it was taken
(`store.lock_acquired_at`). The PID written inside is for a human reading it; nothing parses
it. Old-style files that nobody flocks, such as the leftover `capture-*` PID files from before
this change, read as free and are simply taken by the next job; nobody needs to remove them.
`ccw doctor` asks without taking, and prints a `locks` line naming every lock held right now
(`none held` when idle).

**The one deploy hazard.** A `ccw` from before this change writes PID files; a `ccw` from after
takes flocks; the two do not see each other's locks. So reinstall the frozen `ccw` only while
nothing holds a lock:

1. From outside the repo, check the installed binary's view:
   ```
   env -u VIRTUAL_ENV PATH="$HOME/.local/bin:/usr/bin:/bin" ~/.local/bin/ccw doctor
   ```
   Before the reinstall that binary predates the `locks` line, so also check by eye that no
   `ccw sweep`, `ccw build` or `ccw repair` process is running and that no launchd job is due
   (see "Scheduled jobs" above).
2. Reinstall from the repo root (CLAUDE.md, "`ccw` IS INSTALLED AS A FROZEN SNAPSHOT").
3. Run the step 1 command again. It must now print `locks       none held`.

## The two consumers of `ccw doctor`

`ccw doctor`'s TEXT OUTPUT and EXIT CODE are a public compatibility surface: two
independent scripts, neither owned by this repo's own test suite, parse them. Changing
doctor's wording or exit-code semantics without checking both can break either silently.

**`ccw-watch`** (external, `fifty-shades-of-dotfiles`). **STALE BELOW THIS LINE, corrected
2026-09-28 (ticket 44): `ccw-watch` STOPPED calling `ccw doctor` on 2026-09-07.** Its own
header says so ("NARROWED 2026-09-07. IT NO LONGER ASKS `ccw doctor` ANYTHING"): it now
checks only that the capture plugin is installed and reports `capture installed -- ccw
<version>, plugin <hash>` at SessionStart. So `ccw-freshness-check.py` below is the ONLY
consumer of doctor's text and exit code, and the only doctor wording it depends on is the
literal `Uncaptured: <N> session` prefix (regex `Uncaptured:\s*(\d+)\s*session`) plus
the exit code. The account that follows is kept as the record of what `ccw-watch` did
until 2026-09-07. Ran `ccw doctor` at the start of
EVERY Claude Code session in EVERY project on this machine (not just this repo). On a
non-zero exit code it showed an escalating banner:
- day 0-2: a plain red line, `RED capture is NOT working -- <N>d`, plus the FAILING
  check's own detail text verbatim (doctor already names what's wrong and by how much;
  `ccw-watch` does not re-word it).
- day 3-6: a louder boxed banner plus a spoken voice alert.
- day 7+: the loudest banner, spoken every session.

Only clears when `ccw doctor` reports healthy again, or a deliberate
`ccw-watch --snooze <days>`. State (whether currently broken, and since when) lives in
`~/.local/state/ccw-watch/capture.state` - **a single snapshot file, overwritten on every
check**. It records "broken since" as an epoch timestamp while broken, but the moment
doctor reports healthy again that timestamp is gone - there is no history of past broken
periods anywhere, only the live/current state.

**`ccw-freshness-check.py`** (this repo, `plugins/cc-capture/hooks/`, ticket 24.7). Runs at
SessionStart too, but only via the `cc-capture@cc-warehouse` plugin's own hook wiring, and
its trigger is `ccw doctor`'s EXIT CODE specifically (not the raw `Uncaptured: N` figure,
which sits at 200-350 permanently on this machine by design and is explicitly
non-blocking). **Since 2026-09-29 (W-20260929-A93, rulings: Gavin) it escalates on how LONG
capture has been continuously broken, not on a count of session starts, and it runs in the
background.** The first failing doctor verdict stamps `broken_since` in
`~/.claude/logs/ccw-freshness-state.json`; the first healthy check clears it. Broken under 30
minutes: logged as `info` and handed to the session only. 30 minutes: a desktop
notification (`warn`). 2 hours: desktop plus the spoken alert (`alert`). Each tier raises its
channel ONCE per outage (later checks log at the same status and tell the session only).
An outage is only as long as its evidence: a failing check continues it only if the previous
failing check is under an hour old, so a night or a weekend with no check between two blips
is two outages, and a spoken alert always rests on three or more failing checks. A check that
got NO answer (timeout, hang, or killed: `claude -p` kills async hooks at teardown) is logged
as `unknown`, tells the session "could not check capture", and neither opens nor extends an
outage; once unanswered checks have run unbroken for 2 hours (no real verdict between them, no
gap over an hour) they raise ONE desktop-only notice, `unknown-notice`, never voice. A state file that exists but cannot be read, or cannot be written, warns at once
rather than restarting the clock. Failing launchd jobs run the same clock from when the hook
first saw them failing, with their own dedup per job. Archive folders `ccw repair` refuses to
re-render run it from `oldest_refusal_at` in repair's latest `repair-summary` line in the
warehouse's `logs/capture.jsonl` (the warehouse root is taken from doctor's own `config` line;
CCW_ROOT, then `~/cc-warehouse-data`, only when doctor gave no answer) (a summary with 0 clears it; a reminder within 10 minutes of
repair's own run waits one check, because repair alerts on a new refusal itself).
(Sent back and changed the same day; see the CHANGELOG.) `hooks.json` marks the entry
`"async": true`, so a session start never waits on doctor; Claude Code then drops the hook's
plain stdout and delivers its JSON `additionalContext` to the MODEL on the next turn, never to
the screen, and enforces no timeout (code.claude.com/docs/en/hooks, checked against the
installed 2.1.284 binary). So the desktop and voice channels are the only ones that reach a
human, and the script bounds itself (`_DOCTOR_TIMEOUT`, 120 s; 45 s until 24 Dec 2026).
**Since 24 Dec 2026 (engage #12800; Gavin: low priority, and less often) the check is light.**
Doctor runs at nice 19 and, on a Mac, in the background band. A GOOD verdict stands for 30
minutes (`_REUSE_OK_S`): a start inside it logs `reused` with the verdict's age and asks
doctor nothing, while the scheduled jobs and repair's refusals are still checked. Only a good
verdict is reused; a failure, a timeout or a killed check is asked again at the next start,
and so is a good one once `ccw-hook.log` holds a capture failure newer than it. What that
gives up: a fault that leaves no error line (the share unmounted, a hook that stopped firing)
is heard up to 30 minutes later. A start whose check got no answer also says how old the last
good verdict is, once that is over 3 hours. Pinned by `tests/test_cc_capture_freshness_light.py`. A kernel `flock` on
`~/.claude/logs/ccw-freshness.lock`, which the doctor child inherits, means panes starting
together run ONE doctor; the others log `reused` and hand on the last lines. A lock held more
than 5 minutes is a hung check: those panes log `unknown` and never alert. Only the lock holder
raises anything, and only it checks the jobs and the refusals. Pinned by
`tests/test_cc_capture_freshness_timing.py`. It logs
every check (both pass and warn) as a durable JSON line in `~/.claude/logs/ccw-hook.log`
(`source: "ccw-freshness-check"`) - unlike `ccw-watch`, this one keeps real history, since
it's an append-only log rather than an overwritten snapshot. Its message text names the
raw uncaptured count in the wording (e.g. "capture check failed (246 uncaptured)"), which
can read as if THAT number is the problem even when the real failing check is something
else entirely (e.g. desync) - a real weakness in the message clarity, not the detection
logic, confirmed during a 2026-09-01 investigation (ticket 34's own account has the
detail).

**What doctor's `desync` line checks at SessionStart, since 2026-09-29 (W-20260929-A74;
ruling: Gavin, option 1).** It is a QUICK check over the 25 most recently started
archive folders: every file each folder's manifest lists (the payload, sub-agents,
tool results, file-history, pastes, `prompts.jsonl`, `custom-title.json`) must be
PRESENT and the RIGHT SIZE, compared by `stat` against sizes already recorded (each
manifest record's `bytes`, and the catalog's `size_bytes` for the payload). It opens
`manifest.json` and nothing else, hashes nothing and parses no JSONL; the hidden flag
and the folder name come from the catalog row. The line says so: `(quick check:
present and right size; ccw repair checks hashes)`. Why: the full sha256 check over
those 25 folders read 118 MB in 557 opens over the network share and took 17 to 44 s,
against the freshness hook's 45 s, and a timeout counts as a failure. Measured after
the change on the same machine: whole `ccw doctor` 7 to 10 s (was 14 to 45 s), the
desync step alone 3.5 s cold and 0.2 s warm.
**What it cannot see, accepted:** a file whose bytes changed but whose length did
not. The FULL check still runs daily in `ccw repair` (same 25 folders, every file
sha256-hashed and the payload parsed) and weekly-or-by-hand in `ccw archive --verify`,
so such a change is DETECTED within a day. A manifest record written before records
carried `bytes` is hashed instead of skipped. Pinned by
`tests/test_doctor_quick_desync.py`.
**What repair does with what it finds, since 2026-09-29 (W-20260929-A82, A88; rulings:
Gavin, F1, F2, F3, then the send-back the same day).** Until then every writer that
re-renders a folder (`ccw build`, a sweep that stores anything, the weekly `ccw archive
--to` job, `ccw repair`) rebuilt the manifest's records from the files on disk, so a
changed file was recorded as the new truth and every later check read the folder as
clean (verified in a test sandbox). Now:

- **No writer adopts damage.** A copied companion file (tool results, workflows,
  file-history, todos, pastes) that changed or vanished keeps its OLD record, because
  ccw never rewrites or deletes one. A sub-agent keeps its old record when it changed
  without growing or vanished; one that GREW is adopted (a live resume), and "grew"
  means APPENDED: longer, AND the sha256 of its first <recorded bytes> bytes equals the
  old record. A longer file that is not the old bytes plus more is held. **Not
  covered:** `prompts.jsonl` and `custom-title.json`, which ccw itself rewrites; a
  change to either is adopted by the next render, and repair re-renders it too.
- **A transcript with blocks of zeros is mended, since 2026-12-25 (#13012).** When the
  archived JSONL is the source in `~/.claude` with some bytes turned to zero and nothing
  else different, and that source hashes to the catalog's head, repair writes the source
  back. Any other changed transcript stays held. Look for `write-fault` lines in
  `logs/capture.jsonl`: each names a write the drive damaged, a copy that was mended, or a manifest the drive failed to read (its folder is built again).
- **An unreadable `manifest.json` is never replaced, and the folder is HELD.**
  `ccw build`, every sweep and the weekly `ccw archive --to` job skip that folder,
  write a `writer-held` line to `logs/capture.jsonl` (each also says
  `N held for repair` in its summary), and do NOT
  fail their run for it. `ccw repair` then counts the folder in
  `repair-summary` and raises its one alert, even when the folder is outside its
  25-folder sample. It stays held until a human fixes or removes the manifest.
- **Half-written temp files are never recorded.** A name shaped like ccw's own temp
  file (`.<name>.<8 chars>.tmp`) is left out of every manifest and dropped from an old
  one. Repair names any it finds on stderr and in a `repair-stray-temp` log line; it
  never deletes one.
- **Repair re-renders only what ccw explains:** a missing page (the render child died,
  ticket 32); a missing `manifest.json` when every copied file still matches its
  original in `~/.claude` byte for byte; a payload that hashes to the catalog head (a
  re-capture); a grown sub-agent; a changed `prompts.jsonl` or `custom-title.json`.
- **Anything else is first RESTORED when it can be:** if a file in `~/.claude` hashes
  to exactly the manifest's record, repair copies it back byte for byte. The changed
  copy is set aside first under `<archive>/_not-sessions/displaced/`, never destroyed.
  Each distinct changed copy gets its own name there (`<file>.<first 12 of its
  sha256>`); nothing in ccw ever deletes, rewrites or reports anything under
  `displaced/`, and no check counts it as a stray. It is the human's to keep or clear.
- **What cannot be restored is HELD:** the folder is left untouched, whole even when
  pages are also missing. Repair prints `held, left untouched, ccw cannot explain:
  ...` on stderr, writes an `error` log line, and raises ONE desktop and voice alert
  per folder and problem set (the `repair-refused` log line is the dedup record).
  Every run re-checks every held folder, even after newer sessions push it out of the
  25-folder sample, and a held folder stays counted until it verifies clean.
- **The count the start-up hook reads.** Every repair run appends one line to
  `~/cc-warehouse-data/logs/capture.jsonl`: `"status": "repair-summary"` with
  `open_refusals` (every held folder) and `oldest_refusal_at` (when the oldest was
  first held). Exit 1 is kept for repair's own failures.
- **While a batch is running** (a batch lock held), a mismatch on a file written AFTER
  that lock was taken, and after its manifest, is the batch's own write: repair logs
  one `pending` line and leaves it for the batch's build. Anything written before the
  lock was taken is judged normally, so earlier damage is still held
  even when repair runs while a sweep is going.

**Clearing a held folder** (a human decision). Look first at the ORIGINAL in
`~/.claude/projects/<project>/<session-id>/` (Claude Code keeps it for 1,825 days on this
machine, verified 2026-09-29). Do NOT use the SanDisk copy; it is hands-off.

1. **Restore the original.** If the original in `~/.claude` still has the right bytes,
   repair already restored it; a folder that is still held means the original changed
   or is gone. If you have the right bytes from elsewhere, put them back into the
   archive folder at the same path; the next repair sees the folder verify clean and
   closes the refusal.
2. **Accept the new bytes** (only for a changed payload, `prompts.jsonl` or
   `custom-title.json`). Re-render the folder by hand; `<short>` is in the repair log
   line:

   ```
   ccw render --session s:<short>
   ```

   A companion file or sub-agent cannot be accepted this way: the rule above keeps its
   old record on purpose. For those, restore is the only way to clear.

Then run the job once so the summary line updates without waiting for 15:30:

```
launchctl kickstart gui/$(id -u)/com.captaincodeau.ccw-repair
```

Pinned by `tests/test_writers_keep_evidence.py`, `tests/test_repair_refuses_unexplained.py`
and `tests/test_repair_sendback.py`.

## Dirty-folder markers and the post-sweep build (2026-11-29)

After a sweep that stored or copied anything, `ccw sweep` builds. That build re-hashes a
folder's sub-agents and companion files only when a marker names the folder:
`<archive>/_not-sessions/dirty-folders/<YYYY-MM-DD>/<id>.json`, written by every
writer of those contents (hook and sweep alike, on any machine). The check it records is
`archive-checked.json` in the warehouse folder, holding the time the last post-sweep
build started. What to expect:

- The first sweep after installing this change runs the full check (no record yet),
  as long as the nights before it. The nights after it are short.
- A stderr line starting "ccw: dirty-folder mark failed:", and a `mark-failed` line in
  `logs/capture.jsonl`, mean the next post-sweep build runs the full check. Nothing is
  lost; it costs one long night.
- The markers are small and are never removed. Nothing reads one older than the last
  check minus a day.
- `ccw build` and `ccw archive --to ... --verify` by hand still check and hash everything.
- `ccw archive --to ... --marked` (since 2026-12-25, #11481) uses the same markers: it re-hashes
  side files only in marked folders. Use it only where a full `--verify` follows; for this archive that is
  the server's, the next day.
- A sweep keeps `subagents-filed.json` in the warehouse folder (#8759): the sub-agents already
  filed. Each archived copy is still read in full once in 7 days. Deleting the file is safe; the
  next sweep reads every copy once.

## Searching every machine's archive: `ccw search` (2026-12-10, #8549, closed 10 Dec 2026)

`ccw search WORDS...` finds sessions by the words in them, across every archive root
named in `[search.roots.<machine>]` (see `docs/reference-config.toml`), and prints the
machine each hit came from. It reads only its index, `<root>/search.sqlite` in the
warehouse folder; no share needs to be mounted to search.

- **One project on several machines:** a label is built from the project's path on its own
  machine, so one project has a different label on each. `--project NAME` therefore
  matches a label equal to NAME or ending in `-NAME` (`--project fifty-shades-of-dotfiles`
  finds it on every machine), and the footer names the labels when it matched more than
  one. Each machine's sessions are kept as their own rows: none hides another.
- **Refreshing the index:** `ccw search --update`. Per root it opens only the session
  JSONL files whose size or modification time changed since the last update, drops the
  rows of folders gone from the root, and prints one summary line per root with the
  root's last sweep time (its `_heartbeat.json`). `--update --rebuild` reads every
  folder again; a root that cannot be reached keeps its old rows even then.
- **Shares:** a root whose `path` holds no `_archive-root.json` and has a `mount` URL is
  mounted with macOS `mount volume` (the login comes from the Keychain), read, and
  unmounted again in the same run. A share that was already mounted is left mounted. A
  root that is still not there is reported as "not reachable", keeps its rows, and the
  update exits 1; every later search names it in a "note:" line with the time its rows
  date from.
- **While the sweep runs:** `--update` never reads this machine's own `archive_root`
  while `ccw sweep` holds its lock; it says so, keeps that root's rows and exits 1. Run
  it again when the sweep is done.
- **What is indexed:** user prompts, the assistant's text replies, and the session title.
  Not tool calls, tool output or sub-agent transcripts. Hidden sessions (warmups, empty
  starts) are indexed but listed only with `--all`, marked `[hidden]`.
- **Keys:** a hit on this machine's own archive root prints the catalog's `s:` key, so
  `ccw render --session s:<key>` works on it; a hit from another machine prints the
  first 12 hex of its JSONL's sha256.
- **Nothing is scheduled.** The index is refreshed only when someone runs `--update`.
- The index is disposable: moving `search.sqlite` to the Trash and running `--update`
  makes it again.

## "share away": a share mounted only for the sweep (2026-11-28)

On a machine whose `archive_root` is a share mounted only while its sweep runs
(Network_Plan's every-machine design, item 5), the root between sweeps is an empty
mount point with no marker. The SessionEnd hook refuses it and, with `keep_objects =
true`, keeps the session in the vault; the next sweep files it. `ccw doctor` reads that
state as "share away", not broken:

```
  ok   desync      share away: not checked, the archive is not mounted
  ok   unreadable  share away: not checked, the archive is not mounted
  ok   archive root share away: 2 capture(s) refused and kept locally since <time>; last share write <time> (<machine>); FAILs after 3 days with no share write
  FAIL archive root share away for 5 days: 2 capture(s) refused, kept only on this machine; last share write <time> (<machine>), more than 3 days ago (share_away_days = 3); MISSING at <root>: the share is not mounted here ...
```

- **When it applies:** `archive_root` set, `keep_objects = true`, no marker, and the root
  absent or an EMPTY folder. Anything else keeps the ordinary `archive root` FAIL: the
  vault off (nothing else holds the sessions), an unmarked folder with content (a real
  tree that needs `--init`), a bad marker, or a warehouse overlap. The Mac, whose share is
  mounted all the time and which runs `keep_objects = false`, is unchanged.
- **`heartbeat.json` has an outside reader:** dotfiles' `ccw-watch` reads `at`, `share` and
  `share_written_at` at every session start and warns when the share copy is over 3 days old. Tell
  dotfiles-main before changing those keys.
- **The clock:** the LOCAL `heartbeat.json` in the warehouse root, written by the sweep;
  never the share's copy. The last share write is its `share_written_at`, else `at` when
  `share` is "written". No heartbeat, an unreadable one, or no proof the share was ever
  written is a FAIL. The threshold is `share_away_days` (default 3; see
  `docs/reference-config.toml`); a laptop that stays home while its owner travels sets it
  longer.
- **The count** is of captures refused since the last share write (a session that ends twice counts twice), from
  `capture.jsonl`'s "archive write refused" lines, plus the heartbeat's `unfiled` when non
  zero. Nothing can look at the share while it is away.
- **The FAIL line never carries the `--init` hint**, because adopting an empty mount point
  as an archive would fork the tree.
- **The render child** writes the local projection, skips the archive mirror, logs one
  `info` line ("render: share away, local projection only ...") and exits 0, with no
  error notification. The next sweep's build files the archive copy.
- **The consumers:** the exit code is 0 while share away is ok, so `ccw-freshness-check.py`
  stays silent; the `Uncaptured: <N> session` line is unchanged.

Pinned by `tests/test_doctor_share_away.py`.

## The `sidecars` line, and the alert that is not a banner (ticket 38, 2026-09-08)

`ccw doctor` gained a THIRD kind of line in 0.1.3, and its whole design is about not
becoming a fourth thing that shouts:

```
  ok   sidecars    0 folder(s) with unarchived siblings; 39 sidecar dir(s) without a transcript
       sidecars    3 folder(s) with unarchived siblings, e.g. widget/2026...: zzz-probe; 39 sidecar dir(s) without a transcript
```

**It is NEVER blocking.** It does not move `ccw doctor`'s exit code, so neither
consumer above ever sees it: `ccw-watch` branched on the exit code and grepped for
`^\s*FAIL` (until 2026-09-07, see above), and `ccw-freshness-check.py` escalates on the exit code.

**SINCE TICKET 44b (2026-09-28) THE FIGURE IS MEASURED BY `ccw sweep`, NOT BY DOCTOR.**
This line and the `prompts` line are still corpus-wide, but reading one file in every
one of 31k archive folders at every SessionStart was 62k file opens, and with
`archive_root` on a network share that alone is minutes against a 55 s hook budget. The
daily sweep, which lists every folder anyway, now writes both figures to
`~/cc-warehouse-data/logs/coverage.json` after its post-sweep build, and doctor prints
them with the sweep's timestamp: `... (as of 2026-09-28T02:31:07+00:00)`. Before the
first sweep after upgrading, doctor prints `not measured yet: the next ccw sweep writes
logs/coverage.json` and stays `ok`. `ccw status`, which is run by hand, still walks and
reports live figures. The same ticket moved doctor's other tree walks to the catalog:
one `ccw doctor` used to make 292,286 filesystem calls under `archive_root` (measured
2026-09-28); it now touches only the 25 most recently captured folders.

**The SessionEnd hook's budget, recorded here because ticket 44 moves the archive onto a
slower disk.** SUPERSEDED IN PART 2026-10-01 (W-20261001-A65): the 45 s in
`plugins/cc-capture/hooks/hooks.json` was never the real budget. Measured with a
`claude -p` probe on Claude Code 2.1.286, a PLUGIN hook's `timeout` does not raise the
SessionEnd budget; only a settings-file hook's does, so the hook got about 1.5 s (10 s in
a pj session) before SIGTERM to its process group. The hook now returns at once and a
detached runner, outside that group, does the work below with the same 40 s ceiling on
`ccw hook`. The rest of this paragraph is the state before that change.
`plugins/cc-capture/hooks/hooks.json` gives `ccw-hook.py` 45 s and the
wrapper kills the `ccw hook` child at 40 s. The ONLY synchronous write to `archive_root`
inside that budget is the session's JSONL (`capture._archive_source`); rendering and the
companion copies run in detached children afterwards. Measured locally the capture
median is 69 ms, p95 0.5 s; on the share about 0.5 s typical and 2 s at p99. A payload
above roughly 90 MB would not finish in 40 s at the share's 2.4 MB/s; exactly one
archived session (114 MB) is that large, and a killed hook is not a lost session: the
next `ccw sweep` captures it. Both are pinned
by tests that run their REAL sed and grep commands against a report carrying an
anomaly. This is deliberate, and it is the ticket 24.7 lesson: the `Uncaptured: N`
figure on this machine sits between 200 and 350 permanently on a healthy install, and
a threshold on a figure like that printed ALERT at every session start until it was
corrected. A chronic red banner is one nobody reads.

**The attention comes from a macOS notification instead.** `notify.alert` fires only
when a session's `sidecars.json` CHANGES to a non-empty set, so a permanent anomaly is
announced on the run that finds it and never again. It is a detached `osascript`
child, so it cannot block the capture hook, and it is a no-op off macOS. The same
sentence also goes to the voice sink this machine already has configured. Turn it off
with `[notify] desktop_alerts = false`.

**Once per name, since 0.1.7.** An unknown name alerts once across ALL sessions: the
names already announced are kept in `<warehouse>/sidecar-alerted.json` (recorded only
while desktop alerts are on). Before 0.1.7, Claude Code's new `model-calls/` pinged once
for each of 17 sessions. Each folder's `sidecars.json` and the audit log's one
`unarchived-sibling` line per session are unchanged, and a refused copy still alerts.

**Two figures, not one.** `N folder(s) with unarchived siblings` is a job for whoever
adds a copier to `src/cc_warehouse/sidecars.py`. `M sidecar dir(s) without a
transcript` is a property of `~/.claude`'s own layout and is expected to sit at a
small non-zero number forever (39 here); the daily sweep copies them under
`<archive>/_not-sessions/stranded-sidecars/`, so the figure being non-zero is not a
backlog.

**Cost.** The check is corpus-wide (every archive folder, not the 25-folder recency
sample the desync check uses), because the failure it exists to catch was four months
old before anyone saw it. It can afford that because it opens `sidecars.json` and
nothing else: no payload is read and nothing is hashed, pinned by a test that
monkeypatches `store.sha256_hex` to raise.

**What the daily sweep now does extra.** A third pass over every session path,
including the ones reported `skipped_unchanged`, mirroring `tool-results/` and
`workflows/` into their session folders (since 0.1.7 also `subagents/model-calls/` and
`precompact.json`, into every label folder the catalog files the session under). It reads about 135 MB and writes nothing on a
steady-state run; the archive grew about 135 MB once, on the back-fill.

## Real incident this session traced end to end (2026-09-01)

`ccw doctor`'s desync check flagged "110 problems in the 25 most recently captured
folders" this session. `ccw-watch` showed its RED banner (captured verbatim, with a
timestamp, inside the Claude Code session transcript that was running when it fired -
Claude Code saves every hook's stdout as part of that session's own JSONL, so the exact
banner text and firing time are recoverable after the fact by reading that session's
transcript directly, which is how this was confirmed). The root cause and the fix are
both ticket 34's account; this file exists so the NEXT investigation starts from a map
instead of rebuilding one.
