#!/usr/bin/env python3
"""Rebuild the live ccstats dashboard end to end, unattended.

WHY THIS EXISTS. `/dashboard` (the slash command in `.claude/commands/`) is the
operator-facing path: it asks whether to refresh, shows the saved project-exclude
list, and serves the built page over loopback HTTP because the agent's browser
tool refuses `file://`. None of that is needed by a scheduled job. Stripped of
the questions and the throwaway web server, the whole command is two calls:

    collect.py --quiet      # scan transcripts -> <out>/sessions.sqlite
    dashboard.py            # that db -> <out>/claude-code-dashboard-live.html
                            #            + <out>/dashboard-data.json
    export.py               # that db -> <out>/stats-facts.json
    review.py --new         # names any project neither list has ruled on

This script is those four calls plus a log line and a macOS dialog box, so
`launchd` has one program to start instead of four.

THE REVIEW CHECK IS ADVISORY, unlike the other three. It cannot fail the run: a
backlog report that takes down the job it advises on is worse than no report.
It also runs WITHOUT `--record`, which is the whole design: showing a list is not
the operator ruling on it, so this job must never acknowledge one on his behalf.

THE PAGE IS FOR A PERSON; THE TWO JSON FILES ARE FOR A PROGRAM. `dashboard.py`
writes its own payload out beside the page (the SAME string it embeds, so a
fetcher and a reader can never see different numbers), and `export.py` writes a
few kilobytes of top-line numbers. `export.py` runs LAST because it is the least
important of the three: if it fails, the run is reported as failed but nobody
loses the page.

NO FLAG PLUMBING, ON PURPOSE. `dashboard.py` already reads the saved
`dashboard-defaults.json` itself when no `--include`/`--exclude` is passed (see
its `load_default_filters`), so this script deliberately passes neither. Adding
a copy of that logic here is exactly the drift that function was written to
close.

OUTPUT CONVENTION: `--quiet` prints nothing when everything worked, and prints
the full run on any failure. An empty log is therefore the healthy state, and a
non-empty log always means something needs a look. (The three `ccw` jobs shared
this convention until 2026-10-10; since W-20261010-A12 they print one dated line
per run even under `--quiet`. This job keeps the empty-log convention.)

THE DIALOG IS THE POINT OF A SCHEDULED JOB YOU CANNOT SEE. A `launchd` job
leaves no trace on screen, and this one's healthy log is deliberately empty, so
without something on screen there is no way to tell "ran fine at 13:00" from
"never fired at all". Every completion opens one dialog box, success or failure,
naming the program that ran and the full path of the page it wrote, with
buttons that open the page, reveal the page's folder, or reveal this script.
`--no-notify` turns it off for a hand run.

IT STAYS UNTIL IT IS CLOSED (operator, 2026-12-25), and it has a Close button.
Until then it closed itself after five minutes, and had no Close because
AppleScript's `display dialog` allows three buttons at most. `result_box.js`, beside
this file, draws the box with the system's own alert, which has no such limit.

THE JOB NEVER WAITS FOR IT. launchd starts no second run while the first is still
going, so a job that waited for a click would skip the next day's rebuild. The box
runs in a process of its own (`--box`) and the job ends straight away. A new box
closes the one before it, so they never pile up.

A BOX, NOT A BANNER, by the operator's explicit choice (2026-09-04): a banner
was built first and rejected in favour of something with a button to press. The
box now waits on screen until it is closed, so a run nobody sat in front of is
still seen.

THE PAGE PATH IS READ BACK FROM THE CHILD, not recomputed here. `dashboard.py`
prints the absolute path it actually wrote; parsing that line means the banner
can never name a file a different output root would have produced.

DEGRADED BUILD, ON PURPOSE. If the scan fails, the page is still rebuilt from
whatever `sessions.sqlite` already holds - a slightly stale dashboard beats no
dashboard - but the exit code is still non-zero so the failure is recorded.

Writes nothing itself. Both children resolve their own output root the usual way
(`CCSTATS_OUT`, else `~/.cc-warehouse/stats`), and `common.resolve_out` already
refuses a root inside this repo, `~/.claude`, the archive or the warehouse data
root.

    uv run python3 tools/ccstats/refresh.py [--quiet] [--skip-collect] [--no-notify]

Day to day operation - run it now, read the log, change the time, turn it off -
is in CHEATSHEET.md, beside this file.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ME = Path(__file__).resolve()
MIN_PYTHON = (3, 12)
FLAGS = {"--quiet", "--skip-collect", "--no-notify", "-h", "--help"}
USAGE = "uv run python3 tools/ccstats/refresh.py [--quiet] [--skip-collect] [--no-notify]"

PAGE_NAME = "claude-code-dashboard-live.html"
# How many unsorted projects the box names: the box cannot scroll, and there can be
# hundreds of them.
REVIEW_MAX_LINES = 5
# `review.py --new`: "<n> since / <n> all   <project>", or a pattern gone stale.
REVIEW_ROW = re.compile(r"\s*(\d+) since /\s*(\d+) all\s+(.+)")
# What `collect.py` says, even under `--quiet`, when the archive's nightly list let it
# down. The box must say it: the numbers are right, so a dead list only looks slow.
WALKED = "note: walked the archive, its list was not used: "
GONE = re.compile(r"note: (\d+) listed file\(s\) are gone and were not counted: .*")
DATA_NAME = "dashboard-data.json"
FACTS_NAME = "stats-facts.json"
OSASCRIPT = "/usr/bin/osascript"
OPEN = "/usr/bin/open"
PKILL = "/usr/bin/pkill"

BOX = HERE / "result_box.js"
# Long enough to see a box that could not open; the job then ends without it.
BOX_START_SECONDS = 3
OPEN_PAGE = "Open page"
SHOW_FOLDER = "Show page folder"
SHOW_SCRIPT = "Show script"
CLOSE = "Close"


def _run(script: str, args: list[str], log: list[str]) -> tuple[bool, str]:
    """Run one sibling script with THIS interpreter. (exited-zero, its stdout).

    `sys.executable` rather than a bare `python3`: the whole point of naming a
    known-good interpreter in the launchd plist is that the children inherit it,
    instead of re-resolving `python3` against launchd's near-empty PATH (where on
    macOS it would find the 3.9 system build and fail on `tomllib`).
    """
    cmd = [sys.executable, str(HERE / script), *args]
    log.append(f"  $ {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    for stream in (proc.stdout, proc.stderr):
        for line in stream.splitlines():
            log.append(f"  | {line}")
    if proc.returncode != 0:
        log.append(f"  ! {script} exited {proc.returncode}")
        return False, proc.stdout
    return True, proc.stdout


def _path_named(stdout: str, filename: str) -> str | None:
    """The absolute path of `filename` out of a child's own success line.

    Every one of these lines is `<path>  (<parenthetical>)`, so the path is
    everything before the two spaces that open it. Returns None rather than
    guessing if no line names that file, or the line has been reshaped - a box
    that names no file is honest, one that names the wrong file is not.

    Matching on the FILENAME, not on line position, is what lets `dashboard.py`
    print a second path line without this reading back the wrong one.
    """
    for line in stdout.splitlines():
        if filename in line:
            return line.split("  (")[0].strip() or None
    return None


def page_path(dashboard_stdout: str) -> str | None:
    """The page path out of `dashboard.py`'s stdout. Read by `ccw`-adjacent
    callers and by this script's own dialog, so it keeps its own name."""
    return _path_named(dashboard_stdout, PAGE_NAME)



def _plain_duration(seconds: float) -> str:
    """5919 seconds as "1 h 39 min": a bare count of seconds says nothing."""
    whole = round(seconds)
    if whole < 60:
        return f"{whole} s"
    minutes = round(whole / 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def _from_home(path: str) -> str:
    """The path as the box shows it, from `~`."""
    home = f"{Path.home()}/"
    return f"~/{path[len(home):]}" if path.startswith(home) else path


def _review_lines(review_stdout: str) -> list[str]:
    """`review.py --new`'s findings in the box's words; nothing when there are none."""
    projects: list[str] = []
    others: list[str] = []
    for line in review_stdout.strip().splitlines():
        row = REVIEW_ROW.fullmatch(line)
        if row:
            projects.append(f"{int(row[1]):,} sessions: {row[3]}")
        else:
            others.append(line.strip())
    lines: list[str] = []
    if projects:
        named = projects[:REVIEW_MAX_LINES]
        lines += [
            "",
            f"Projects you have not sorted yet: {len(projects)}",
            "They count in the numbers until you leave them out.",
            *named,
        ]
        if len(projects) > len(named):
            lines.append(f"and {len(projects) - len(named)} more")
    if others:
        lines += ["", f"Filters that need a look: {len(others)}", *others[:REVIEW_MAX_LINES]]
    if lines:
        lines.append("The whole list: review.py --new, in the same folder as the script.")
    return lines


def _list_lines(collect_stdout: str) -> list[str]:
    """What the box says about the archive's list of files; nothing on a good day."""
    lines: list[str] = []
    for line in collect_stdout.splitlines():
        if line.startswith(WALKED):
            lines += [
                "",
                "Slow today: the server's list of files could not be used,"
                " so this looked into every folder.",
                f"Why: {line.removeprefix(WALKED)}",
            ]
        elif gone := GONE.fullmatch(line):
            lines += ["", f"Not counted: {gone[1]} session file(s) on the list that are gone."]
    return lines


def notify(title: str, message: str, page: str | None, log: list[str]) -> bool:
    """Start the box in a process of its own. True when it opened. Never raises.

    The caller needs the answer because a box that silently failed to appear looks
    exactly like a job that never fired. It is deliberately NOT part of the exit
    status: a notifier that can take down the job it reports on is worse than none.

    The page buttons are offered only when a page was actually written, so the box
    can never hand out a button that opens nothing.
    """
    spec = {
        "title": title,
        "text": message,
        "buttons": [OPEN_PAGE, SHOW_FOLDER, SHOW_SCRIPT, CLOSE] if page else [CLOSE, SHOW_SCRIPT],
        "ok": page is not None,
        "page": page,
    }
    try:
        # A new session, so launchd does not end the box together with the job.
        box = subprocess.Popen(
            [sys.executable, str(ME), "--box", json.dumps(spec)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        log.append(f"  ! dialog not shown: {exc}")
        return False
    try:
        out, _ = box.communicate(timeout=BOX_START_SECONDS)
    except subprocess.TimeoutExpired:
        return True  # still open, and it stays open after this job ends
    log.extend(out.splitlines())
    return box.returncode == 0


def show_box(spec: dict[str, object]) -> int:
    """The box's own process: close the box before it, show this one, do as it says."""
    log: list[str] = []
    shown = False
    try:
        subprocess.run(
            [PKILL, "-f", f"^{OSASCRIPT} .*{re.escape(str(BOX))}"], capture_output=True, check=False
        )
        proc = subprocess.run(
            [OSASCRIPT, "-l", "JavaScript", str(BOX), json.dumps(spec)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode > 0:
            log.append(f"  ! dialog not shown: osascript exited {proc.returncode}")
            log += [f"  ! {line}" for line in proc.stderr.splitlines()]
        else:  # below zero: a newer box closed this one
            shown = True
            page = spec.get("page")
            _act_on(proc.stdout.strip(), page if isinstance(page, str) else None, log)
    except OSError as exc:
        log.append(f"  ! dialog not shown: {exc}")
    if log:
        print("\n".join(log))
    return 0 if shown else 1


def _act_on(pressed: str | None, page: str | None, log: list[str]) -> None:
    """Do what the pressed button says. Unknown, absent or Close does nothing.

    `open -R` rather than `open` for the two "show me where it lives" buttons:
    it opens the enclosing folder AND selects the file inside it, which is what
    "take me to it" means. `open` on the page itself hands it to the browser.
    """
    if pressed == OPEN_PAGE and page:
        _open([page], log)
    elif pressed == SHOW_FOLDER and page:
        _open(["-R", page], log)
    elif pressed == SHOW_SCRIPT:
        _open(["-R", str(ME)], log)


def _open(args: list[str], log: list[str]) -> None:
    """`/usr/bin/open`, failing quietly into the log like everything else here."""
    try:
        proc = subprocess.run([OPEN, *args], capture_output=True, text=True, check=False)
    except OSError as exc:
        log.append(f"  ! open {args} failed: {exc}")
        return
    if proc.returncode != 0:
        log.append(f"  ! open {args} exited {proc.returncode}")
        for line in proc.stderr.splitlines():
            log.append(f"  ! {line}")


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--box":
        return show_box(json.loads(argv[1]))
    unknown = [a for a in argv if a not in FLAGS]
    if unknown:
        print(f"error: unknown argument(s): {unknown!r}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    if "-h" in argv or "--help" in argv:
        print((__doc__ or USAGE).strip())
        return 0

    quiet = "--quiet" in argv
    skip_collect = "--skip-collect" in argv
    want_notify = "--no-notify" not in argv

    if sys.version_info < MIN_PYTHON:
        want = ".".join(str(n) for n in MIN_PYTHON)
        print(
            f"error: needs Python {want}+, running {sys.version.split()[0]} ({sys.executable})",
            file=sys.stderr,
        )
        return 2

    shown = True  # nothing to show is not a failure to show
    started = time.monotonic()
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    log: list[str] = [f"ccstats refresh {stamp}"]
    scan_failed = False
    collect_stdout = ""

    if skip_collect:
        log.append("  --skip-collect: reusing the existing sessions.sqlite")
    else:
        log.append("collect")
        scanned, collect_stdout = _run("collect.py", ["--quiet"], log)
        if not scanned:
            log.append("  scan failed; building the page from the existing database anyway")
            scan_failed = True

    log.append("dashboard")
    built, dashboard_stdout = _run("dashboard.py", [], log)
    page = page_path(dashboard_stdout)
    data = _path_named(dashboard_stdout, DATA_NAME)

    # Last, and with no flags, for the same anti-drift reason `dashboard.py` gets
    # none: it resolves its own output root and its own window.
    log.append("export")
    exported, export_stdout = _run("export.py", [], log)
    card = _path_named(export_stdout, FACTS_NAME)

    # Advisory only: its exit status is deliberately dropped, and it is NEVER
    # given `--record`. See this module's docstring.
    log.append("review")
    # Its stdout is trusted ONLY on a clean exit. A crash mid-print would
    # otherwise put half a line into the dialog, which reads as a real finding.
    reviewed_ok, review_stdout = _run("review.py", ["--new"], log)
    unreviewed = review_stdout.strip() if reviewed_ok else ""

    # ONE definition, not a boolean mutated at four sites. The exit status and
    # the dialog below are then visibly reading the same three facts, and a
    # future fourth child cannot be added while forgetting to flip a flag.
    ok = built and exported and not scan_failed

    if want_notify:
        elapsed = _plain_duration(time.monotonic() - started)
        # Every failure NAMED, not just the worst one. An if/elif ladder
        # ordered by severity silently drops the others: the first version of
        # this said "STALE" for a run where the scan AND the export had both
        # failed, and the export was never mentioned anywhere in the title.
        #
        # STALE still means "the data was not refreshed", which is what a failed
        # SCAN means; an export failure keeps its own word, so nobody goes
        # reading the collector for a fault that is not there.
        faults = []
        if not built:
            faults.append("PAGE FAILED")
        if scan_failed:
            faults.append("STALE")
        if not exported:
            faults.append("EXPORT FAILED")
        what = ", ".join(faults) if faults else "rebuilt"
        title = f"ccstats dashboard {what}"
        lines = [
            f"The run took {elapsed}.",
            "",
            "Page:",
            _from_home(page) if page else "none - no page was written",
            "",
            "Data files:",
            _from_home(data) if data else "none - no payload file was written",
            _from_home(card) if card else "none - no facts card was written",
            "",
            "Script:",
            _from_home(str(ME)),
        ]
        if scan_failed:
            lines += ["", "The scan failed, so the data was not refreshed."]
        if not built:
            lines += ["", "dashboard.py failed. See this job's log."]
        if not exported:
            # Only `stats-facts.json` is export.py's; `dashboard-data.json` was
            # written by dashboard.py and is as fresh as the page beside it.
            lines += ["", "export.py failed, so stats-facts.json may be stale."]
        if not reviewed_ok:
            # A dead advisory check must not look like a clean one. Under
            # `--quiet` the log is suppressed on an otherwise-good run, so
            # without this line a review.py broken for months would be
            # byte-identical to "nothing to review" - and silence is exactly
            # what this feature declares to MEAN "nothing to review".
            lines += ["", "review.py failed; the unreviewed-project check did not run."]
        lines += _list_lines(collect_stdout)
        lines += _review_lines(unreviewed)
        shown = notify(title, "\n".join(lines), page, log)

    # A dialog that failed to appear breaks the quiet convention on purpose.
    # An empty log means "ran fine", and the box is the only other evidence the
    # job ran at all - so losing both at once must never be silent. It still
    # does not change the exit status.
    if not ok or not quiet or not shown:
        print("\n".join(log))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
