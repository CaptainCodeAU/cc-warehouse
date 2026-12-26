---
name: wrap-up
description: End-of-session close-out for cc-warehouse. Finds what this session really touched, runs the gates and the leak scans, checks that a version bump has its pushed tag, that tickets and decisions got their record, and that loose ends are engage records, then commits and pushes. Typed alone it sends you to /session-end, which runs it at its Step 4; `check` runs direct and changes nothing. Model - invoke it only from /session-end's Step 4, never on your own.
argument-hint: "[all(default) | check(report-only) | from-session-end <handoff lines>]"
allowed-tools: Bash, Read, Grep, Glob, Edit, Write
---

# /wrap-up - did this session's work get written down, gated and pushed?

`tools/wrap_up.sh` does the mechanical steps. Why each step is as it is, with its
measurements: `docs/wrap-up-notes.md`; read a step there only when its result surprises you.

**Modes.** `all` (or no argument): the checks, and the writes, commit and push. `check`: every
check, no change. `from-session-end <handoff lines>`: mode `all`, started by /session-end.

## Step H - hand over to /session-end, unless it sent you

**Carry on** when any one holds: the arguments start with `from-session-end` (what follows is the
handoff lines, kept for Step 5); the line `session-end hands over to /wrap-up` appears after the
user's last message; or the mode is `check`. Never hand back to the command that called you.

**Otherwise** stop, and say "Type /session-end instead: it runs this file in its middle."

This command never runs `pj-wrap done` and never writes the captain's log entry: /session-end does.

## Steps 0, 1 and 3 - the facts

```bash
tools/wrap_up.sh facts
```

- **The last sessions:** `entry=yes` (its `captains-log` entry) means that session closed with
  /session-end. `entry=no` on a real session: name it, and take what it left undone into this run.
- **SESSION_START_REF:** the commit HEAD was at when this session began. Put it wherever `REF`
  stands below. NOT MEASURED: say why in the report, use the upstream, and call the results a guess.
- **What was touched:** each commit names its session. Only your own, and your jobs', are yours to
  write up; name another's in the report. A change not committed that you do not know is a STOP: ask.
- **NO PUSHED TAG** for the version: if this session bumped it, follow `RELEASING.md` to the letter
  (its CHANGELOG entry before the tag; the tag publishes to PyPI for good), then watch the run. If
  the bump looks like an accident, ask. If it was not this session's, name the gap.
- **The roll-out:** a newest release above the pin needs a message to the installer's owner, once
  (the companion's `workbench/release-rollout.md`), or a line saying it stays above on purpose.
- **The live plugin:** BEHIND means a hook fix is not live. Follow docs/operations.md, "Picking up a
  change to the plugin's hooks", or name it in the report.

**Nothing changed since REF** (no commit, nothing uncommitted): go to Step 5, then report.

## Step 2 - the gates

```bash
tools/wrap_up.sh gates REF
```

Quote its lines. Green means all 4 shards and both checks. A shard that was refused did not run:
run that shard again alone. Red: fix the cause before anything else here. Not needed again when
the same tree already passed whole this session: quote that run.

## Step 4 - tickets and decisions

- Each `harness/tickets/<nn>-*.md` worked from has a dated line for what happened. One that says
  something false is fixed in place.
- A decision about `ccw`'s own design has its dated entry in `contract/DESIGN.md` section 15. Any
  other goes in `harness/HANDOFFS.md`, or its engage record; say which, and why.

## Step 5 - the session log, and loose ends

- The handoff is the captain's log entry, and only that; `engage-go handoff` draws it. If this run
  made one of the handoff lines false, say which in the report. `HANDOFF.md` is frozen.
- Work worth a dated record gets an entry at the TOP of `harness/HANDOFFS.md`: what happened and its
  proof, never the next step. A new environment trap goes in `harness/GOTCHAS.md`.
- Anything said to be "still open" with no home yet: its ticket's list, or a record:

```bash
engage-go view --search "<a few words>"
engage-go add --done-when "<how we will know it is done>" -- "<title>"
```

## Step 6 - CHANGELOG.md

What a user of `ccw` would notice goes under `## Unreleased`; a release gets its entry before its tag.

## Step 7 - commit, scan, push, in that order

Stage by name, never `git add -A`. The project's identity (CLAUDE.md), a body that says why, the
session line the system gave you, no hand-made `C-*` trailer. Then:

```bash
tools/wrap_up.sh scan REF
```

This is a **public** repo. Push only after `scan: clean`. A hit stops the push; one in a commit
already pushed is said at once to Gavin, since a later commit does not take it back. The scan reads
text that was added, and commit messages. It does not see binary files, nor a file nobody added:
look at the uncommitted list for those. No `git-leak-scan` on this machine: see the notes.

## Step 9 - report

Short bullets: who started this run; the last session's close; REF; the gates' and the scan's lines,
quoted; the release, roll-out and plugin lines; which tickets, decisions and records got an entry;
what was pushed, with any tag; what is open, and what needs Gavin. A check that did not run is NOT
APPLICABLE or NOT MEASURED, each with why, never "clean" or "skipped". Last line: the tree is clean,
or what is not and why. The report goes back to /session-end, which carries on at its Step 5.
