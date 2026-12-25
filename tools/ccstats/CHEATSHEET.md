# CHEATSHEET - the daily dashboard job

Everything you need for `refresh.py` (sitting right beside this file) and the
`launchd` job that runs it. Written 2026-09-04 so the commands do not have to be
remembered. Deeper explanation lives in `README.md`, "Rebuilding it on a schedule";
the whole machine's job list lives in `../../docs/operations.md`.

Paths use `~`, so every command below can be pasted as it is. Every command here
was executed on 2026-09-04 before this file was committed, including the off/on
round trip, so none of them is copied from memory or a man page.

## What happens by itself

Every day at **13:00** the job scans your transcripts, rebuilds the dashboard
page, then shows a box on screen with three buttons.

| Piece | Where |
|---|---|
| The script | `~/CODE/CaptainCodeAU/cc-warehouse/tools/ccstats/refresh.py` |
| The job | `~/Library/LaunchAgents/com.captaincodeau.ccstats-dashboard.plist` |
| The log | `~/.claude/logs/ccstats-dashboard.log` |
| The page it builds | `~/.cc-warehouse/stats/claude-code-dashboard-live.html` |
| The data it exports | `~/.cc-warehouse/stats/dashboard-data.json` (the page's own payload, ~1.6 MB) |
| The facts card | `~/.cc-warehouse/stats/stats-facts.json` (top-line numbers, ~2 KB) |
| Job name (the "label") | `com.captaincodeau.ccstats-dashboard` |

## The box that appears

| Button | Does |
|---|---|
| `Open page` (the default) | Opens the dashboard in your browser |
| `Show page folder` | Opens Finder at the stats folder, page selected |
| `Show script` | Opens Finder at this folder, `refresh.py` selected |
| `Close` (or the Esc key) | Closes the box and does nothing else |

The box stays until you press a button; it has no timer. The next day's box closes
it if it is still open. The job itself does not wait for it. If the run failed there is
no page to open, so the buttons are `Close` and `Show script`.

"The run took" is how long the whole rebuild took, scan included.

## Run it right now

Through the real job, exactly as 13:00 would (**this is the one to use**):

```
launchctl kickstart -p gui/$(id -u)/com.captaincodeau.ccstats-dashboard
```

Or by hand, from the repo root:

```
uv run python3 tools/ccstats/refresh.py
```

Two flags worth knowing:

```
uv run python3 tools/ccstats/refresh.py --skip-collect   # rebuild page only, ~3s not ~12s
uv run python3 tools/ccstats/refresh.py --no-notify      # no box
```

## Is it healthy?

```
launchctl list com.captaincodeau.ccstats-dashboard
cat ~/.claude/logs/ccstats-dashboard.log
```

Read it like this:

| You see | Means |
|---|---|
| `"LastExitStatus" = 0` and an **empty** log | Healthy. Empty is correct, not broken. |
| `"LastExitStatus" = 0` and log has text | It ran, but the box could not be shown. Read the text. |
| `"LastExitStatus" = 1` | The run failed. The log says why. |
| `"PID"` present | Still running. Usually the box is on screen waiting for you. |
| No such job / nothing listed | The job is not loaded. See "Turn it off / back on". |

An empty log is the healthy state on purpose. (The three `ccw` jobs used the same
convention until 2026-10-10; they now print one dated line per run.) That is also why a box that fails to appear is forced into the log:
otherwise "ran fine" and "never ran" would look identical.

## Open the page without waiting for the job

```
open ~/.cc-warehouse/stats/claude-code-dashboard-live.html
```

## Read the numbers without opening the page

The job writes two JSON files beside the page, for anything that is not a browser.

```
# the top-line numbers, ~2 KB, easy to read by eye or with jq
cat ~/.cc-warehouse/stats/stats-facts.json
jq '.facts.sessions_real, .facts.cost' ~/.cc-warehouse/stats/stats-facts.json

# the page's own payload, ~1.6 MB. `.cols` tells you what each array column means
jq 'keys' ~/.cc-warehouse/stats/dashboard-data.json
jq '.cols.S' ~/.cc-warehouse/stats/dashboard-data.json
```

Build them by hand, without waiting for 13:00:

```
cd ~/CODE/CaptainCodeAU/cc-warehouse
uv run python3 tools/ccstats/dashboard.py    # page + dashboard-data.json
uv run python3 tools/ccstats/export.py       # stats-facts.json only, under a second
```

**THE TWO FILES ARE NARROWED DIFFERENTLY, AND EACH SAYS SO.**

`dashboard-data.json` holds EVERY session, including projects that start unticked -
the page applies the tick list in your browser, so narrowing the data would break its
own controls.

`stats-facts.json` IS narrowed, to the saved start date and the saved project
selection, because whatever renders it has no controls. Check either file with:

```
jq '.scope' ~/.cc-warehouse/stats/stats-facts.json
```

## Change the start date, or which projects count

Both live in one file, `~/.cc-warehouse/stats/dashboard-defaults.json`:

```json
{
  "since":   "2026-06-08",
  "keep":    ["docbrain", "DIB", "chorustic"],
  "include": [],
  "exclude": ["3rdParty-", "private-"]
}
```

**Four keys, and only ONE of them decides what counts.**

| Key | What it does |
|---|---|
| `since` | start date for `stats-facts.json` |
| `keep` | a **ledger**, not a filter. Projects you have ruled as belonging. Nothing reads it to decide the numbers - it exists so `review.py` can tell you what you have never ruled on |
| `include` | a real **allowlist**. Leave it EMPTY. The moment it has anything in it, every project not matching is switched off |
| `exclude` | the **denylist**, and the only one in charge. A project counts unless a pattern here matches it |

- `since` - the start date for `stats-facts.json`. Remove it for the full range.
  A value that is not `YYYY-MM-DD` is ignored, and you get a full-range card
  rather than a failed job.
- `exclude` / `include` - substring patterns, case-insensitive. `exclude` is a
  denylist (matches are switched OFF), `include` an allowlist (only matches are
  switched ON), and `exclude` narrows `include`. **Yours is an exclude list:**
  `include` is empty and `exclude` names the projects to skip. These set both
  which projects start unticked on the page AND which ones the facts card counts.

The page's Projects drop-down has three buttons. **Include all** ticks
everything, **Exclude all** unticks everything, and **My list** goes back to
exactly what this file says - without rewinding the dates the way **Reset**
does. That third set is the same one `stats-facts.json` counts, so the page and
that file can be read side by side.

After editing, rebuild without waiting for 13:00:

```
cd ~/CODE/CaptainCodeAU/cc-warehouse
uv run python3 tools/ccstats/export.py
```

A pattern matching no project prints a warning naming it.

## What have I never ruled on?

```
uv run python3 tools/ccstats/review.py
```

Anything **neither list mentions** prints first, because it is the only part that
needs a decision. Then one row per **pattern** - not per folder - for `keep` and
`exclude`.

| Column | Means |
|---|---|
| `win` | sessions since your start date. This is what reaches `stats-facts.json` |
| `all` | sessions ever. A folder with nothing since June but hundreds behind it is a real project having a quiet month, not a scratch directory |
| `proj` | how many project folders this pattern matches |
| `only` | how many it is the **sole** match for - what you would lose by deleting it |

Three footnotes print themselves when they apply:

- **match nothing** - a typo, or a project that no longer exists. Safe to delete.
- **redundant on their own** - every folder is also held by a pattern that is
  itself pulling its weight. Safe to delete, one or all.
- **keep at least one of** - these patterns cover *each other's* folders and
  nothing else does. Drop any one safely; drop them all and the folders go.

The daily job also names a pattern that has stopped matching anything, so a
rotted list tells you rather than waiting to be asked.

```
uv run python3 tools/ccstats/review.py --projects
```

adds every folder under its pattern, with the shared prefix trimmed off and named.

To clear one, add a pattern to `keep` or `exclude`. To silence it without deciding:

```
uv run python3 tools/ccstats/review.py --new --record
```

The daily job runs `review.py --new` and lists anything new in its box. It NEVER
runs `--record`: showing you a list is not you ruling on it.

**Watch out for short patterns.** Matching is plain substring, so `edge` also
matches `knowledge`, and `bp` would match `webpack`. Harmless today, worth knowing.

**One number in the card ignores all of this on purpose:** `dst_sessions_all`.
It counts sessions hit by a timezone bug that has been fixed, so it has to quote
the whole corpus. It is listed by name in the file, under
`scope.whole_corpus_facts`, with the reason.

## Change which projects start unticked

The list is saved outside this repo at
`~/.cc-warehouse/stats/dashboard-defaults.json`. Easiest way to change it:

```
/dashboard edit-list
```

`refresh.py` never passes its own filters, so whatever is saved there is what
both the scheduled page and a `/dashboard` page use. They cannot drift apart.

## Change the time it runs

Edit `Hour` and `Minute` in
`~/Library/LaunchAgents/com.captaincodeau.ccstats-dashboard.plist`, then reload:

```
launchctl bootout gui/$(id -u)/com.captaincodeau.ccstats-dashboard
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.captaincodeau.ccstats-dashboard.plist
```

Keep it clear of 12:30 (`ccw-sweep`) and 12:45 (`ccw-repair`).

## Turn it off / back on

```
launchctl bootout gui/$(id -u)/com.captaincodeau.ccstats-dashboard                                  # off
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.captaincodeau.ccstats-dashboard.plist   # on
```

To stop only the box but keep the rebuild, add `--no-notify` to the plist's
`ProgramArguments`, then reload with the two commands above.

## When something is wrong

| Symptom | Almost certainly |
|---|---|
| No box, log says `dialog not shown` | `osascript` was blocked. The log line says by what. |
| No box, log empty, exit 0 | The box appeared and closed itself, or you clicked it. |
| Job never fires | Not loaded. Run the `bootstrap` line above, then `launchctl list`. |
| Fails instantly, empty log | The interpreter path is gone. The job uses the repo's own `.venv/bin/python3`, so a deleted `.venv` stops it. Recreate it with `uv sync` in the repo. |
| Page exists but the numbers look old | Title said `STALE`: the scan failed and the old database was reused. The log says why. |

## The two rules that do not bend

- **Never commit `~/.cc-warehouse/stats/`** or anything in it. It holds real
  project names. That is why it lives outside this repo.
- **Never upload the built HTML** anywhere. Same reason.
