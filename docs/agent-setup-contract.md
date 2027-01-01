# Agent setup contract

**Audience: an AI coding agent (e.g. a Claude Code session), not a human reader.**

## The boundary this document sits behind (ruled 2026-09-06)

The dotfiles installer that provisions this machine owns the deterministic parts of
`ccw`'s lifecycle and does them itself, every run, with no AI involved:

- Installing `ccw` if it's missing (`uv tool install cc-warehouse`).
- Upgrading it when it's below the floor version the installer pins (a committed,
  deliberately-bumped constant, not "whatever PyPI currently has") - and reporting,
  never silently auto-installing, when PyPI has something newer than that floor. This is
  a deliberate operator policy (pin + floor + notify), not an oversight: a version bump
  has to be a reviewable, revertable commit, and the installer has to stay safe to run
  offline without ever reaching for something newer on its own.
- Installing and enabling the `cc-capture` plugin if it isn't present at all yet
  (`claude plugin marketplace add` + `claude plugin install` - a first-time install has
  no existing command to change, so there's nothing here that needs a human review).

**You are being invoked because something was found that the installer deliberately does
not resolve on its own** - it needs a decision, not automation. The installer's own
trigger for handing off to you is **whether `~/.config/cc-warehouse/config.toml`
exists**, not whether `ccw doctor` exits cleanly - `doctor` treats a missing config as
fine by design (see Step 2), so exit-code-only detection would have called one of this
project's own real machines perfectly healthy for a month while it sat on a legacy
layout nobody had chosen on purpose. If you land here, treat that as the operator caring
whether this machine is *configured the way they intend*, not just whether capture
happens to work.

Read this whole file before doing anything. Don't assume the prompt that brought you
here told you everything that's wrong - re-run the checks below yourself, since machine
state can drift between the installer running and you starting.

Schema version 2, written 2026-09-06 (revised same day after the installer/agent
boundary above was settled - version 1 had the AI doing the installer's job too). If this
file looks older than a couple of months relative to today, sanity-check the config key
names in the "Configuration" step against `src/cc_warehouse/config.py`'s own docstring -
this project's config schema has changed shape twice already (2026-08-01, 2026-08-02).

## Rules that override everything below

- **Never delete, move, or modify anything under a warehouse's `objects/`, `projections/`,
  or archive folders, or any existing session data anywhere.** This document only ever
  adds missing setup. If a fix would require touching existing session data, stop and
  ask the human instead of proceeding.
- If a config file already exists, **merge in only the missing keys**. Never overwrite an
  existing `config.toml` wholesale - you could erase a per-project override or a setting
  the operator chose on purpose.
- Anything marked **ASK FIRST** below means: use your question tool (e.g. `AskUserQuestion`)
  and wait for an answer before making that specific change. Don't batch it in with
  anything else.
- When you're done, tell the human plainly: what you checked, what was already fine, what
  you changed, and what you asked them versus decided yourself. Don't say something is
  "fixed" unless you re-ran the check and saw it pass.

## Step 1: confirm what the installer should already have handled

These are the installer's job, not yours - but confirm them, since you were handed this
prompt and shouldn't assume anything:

```
command -v ccw && ccw --version
```

If `ccw` is genuinely missing, or its version is below the floor the installer is
supposed to enforce, the installer's own mechanical step didn't run or failed. Tell the
human that plainly rather than quietly doing the installer's job yourself - it's worth
them knowing the installer itself needs attention, not just this machine's `ccw` config.
(If PyPI has something newer than the pinned floor, that's expected and not itself a
problem - pin + floor + notify means upstream is allowed to be ahead; the installer
reports that, it doesn't chase it automatically.)

```
ccw doctor
```

Read the full output. `hook` should read `ok` and name `cc-capture@cc-warehouse` as the
registered SessionEnd hook - if it doesn't, or if it names something that clearly isn't
the capture hook (a stale-doctor-version symptom described in CHANGELOG 0.1.2), the
plugin install step also didn't complete. Same as above: say so, don't silently redo it.

### The interpreter gate: BLOCK on this, do not warn

Both hooks in `plugins/cc-capture/hooks/` need **Python 3.10 or newer**, and
`hooks.json` invokes them as a bare `python3`. Which interpreter answers is therefore
decided entirely by the PATH the hook process inherits, which is not the PATH of any
shell you can see. On the author's own Mac `/usr/bin/python3` is 3.9.6, and under it both
hooks die on their PEP 604 annotations at import time.

This must BLOCK rather than warn, because of how the failure presents: the hook dies
before any of its own error handling can log or speak, so capture silently never runs,
AND `ccw doctor` still reports the hook as ok. Doctor checks that the hook is
REGISTERED, not that it can EXECUTE. Those are different questions and today only the
first one is asked (see `contract/PROPOSALS/doctor-checks-the-hook-can-execute.md`).

Resolve it the way a hook would, with no rc files and PATH only:

```
env -i HOME="$HOME" PATH="$PATH" /bin/sh -c 'command -v python3; python3 -c "import sys; print(sys.version_info >= (3, 10))"'
```

**Read that with care: it answers about the PATH YOU pass it, not the hook's.** There is
one instrument that does not depend on guessing, and it is the log. The hooks cannot run
at all under 3.9, so every successful line in `~/.claude/logs/ccw-hook.log` is itself
proof the interpreter was 3.10+ at that moment. A machine with recent `status": "ok"`
lines has already answered this question by execution.

## Step 2: the actual reason you're here - configuration

The installer handed off to you specifically because `~/.config/cc-warehouse/config.toml`
doesn't exist (or, less commonly, exists but looks incomplete or wrong). This step is
your real job.

No config file means `ccw` is running on built-in defaults: everything gets written to
`~/cc-warehouse-data/objects/` and `~/cc-warehouse-data/projections/` (the old "vault"
layout), with no second copy anywhere and no scheduled catch-up. This is **not an error
and `ccw doctor` will not flag it** - it's a deliberate silent fallback, by design, so a
missing config never blocks a capture (see `config.py`'s own comment on `archive_root`).
Vault-only is a fully supported, working mode - it's what one of this project's own
machines runs today - so don't treat "no config" as broken. It just means nobody has told
`ccw` what this operator actually wants yet, and that's what you're here to find out.

**ASK FIRST**, since this is a real decision about where months of future data will live:

- Does the operator want an archive-first layout (a second, human-readable copy of every
  session, kept current automatically) on this machine? If yes, ask what path
  (this project's own machine keeps it on a network share, off the main drive, but
  don't assume - ask).
- If they say yes, write (creating the file and its parent directory if needed, merging
  rather than overwriting if the file already exists):

  ```toml
  archive_root = "/home/<user>/cc-warehouse-archive"   # or the path they gave you
  ```
  Then mark that directory as the archive root, once (ticket 44a). This is safe
  to run on an empty directory or an existing tree, writes only
  `_archive-root.json`, and creates the directory itself but never its parents:

  ```
  ccw archive --to /home/<user>/cc-warehouse-archive --init
  ```
  Without the marker every writer refuses the archive root and `ccw doctor` reports
  `FAIL archive root`. That refusal is the guard against an unmounted share or a stale
  directory silently becoming a second archive, so never work around it by hand.
  `docs/reference-config.toml` in this repo lists every key this file understands, each
  commented with its default - read it before writing anything, since the schema has
  changed shape before and this document's own memory of the field list can drift.

  Leave `root`, `keep_objects`, and `keep_projections` at their defaults (unset). Do
  **not** set `keep_objects = false` or `keep_projections = false` on a fresh setup -
  those are meant to be flipped only after the archive has been proven correct over time
  on that specific machine (this project's own history calls this a two-stage migration,
  not a first-day setting). If the operator specifically asks to reclaim the duplicate
  space immediately, ASK FIRST again before setting either to false, and only do it if
  `archive_root` is already set and confirmed working.

- If they say no (or you're not sure), leave the file absent or unchanged, and tell the
  human that's a supported choice, not a gap.

**A machine that only sends** has `send_only = true` in its config, and its `ccw doctor` has a
`send` line and `send_only=True` on the `config` line. Its archive is on the server, so never
fix a missing local archive there, never run `--init`, and never take the line out yourself:
that starts a second archive. `ccw health` says how the server's archive is. When doctor FAILs
with `send only: refused`, the `[send]` table is wrong: show the operator the line.

### Step 2b: a machine whose archive is a share folder mounted only during its sweep

Some operators run `ccw` on several machines, each writing its own sessions into its own
folder on a network share. That folder is mounted only while that machine's scheduled
sweep runs, by a unit the operator's system setup owns, not by `ccw` and not by you.
Between sweeps the mount point is an empty, read-only local folder. Use this step only
when the operator has told you this machine is set up that way; otherwise Step 2 above
applies.

The layout, one archive root per machine:

- The share folder for this machine is `<archive-share>/<machine>-archive`: a sibling of
  every other machine's folder, never nested inside another machine's archive root, and
  never shared with another machine. Two machines writing one tree would overwrite each
  other's `project.json` (it is rewritten whole from the local catalog,
  `archive.write_project_files`), and the locks that keep two writers apart are local
  files (`store.acquire_lock` under `<root>/locks`), invisible to another machine.
- On this machine it appears at a local mount point, written here as `<mount-point>`.
- The catalog, the vault (`objects/`) and the locks stay on the local disk.

**The minimum is a build that has the archive root marker (ticket 44a).** The 0.1.4
release does not have it, so on that release no writer checks that the archive root is
the real, mounted share before writing under it. The version number cannot tell you
which build you have: a build with the marker was installed in place at 0.1.4 on this
project's own machine, so `ccw --version` printed 0.1.4 either way. Check for the
feature instead: `ccw archive --help` lists `--init` only on a build with the marker. If
it does not, stop and tell the human that this machine needs the first release after
0.1.4.

**The config file**: `~/.config/cc-warehouse/config.toml`, for the user the sweep runs
as (or `$XDG_CONFIG_HOME/cc-warehouse/config.toml` when that variable is set,
`config.load_config`). To point a run at a different config, set `XDG_CONFIG_HOME`; do
not use `--config`, which most verbs ignore today. These three top-level keys, exactly:

```toml
archive_root = "<mount-point>"
archive_timezone = "<zone>"
keep_objects = true
```

| Key | Value | Same on every machine? | Why |
|---|---|---|---|
| `archive_root` | this machine's own `<mount-point>` | No, one per machine | Where this machine's archive is written. Never another machine's folder, and never inside `root` (refused by `config.layout_problem`). |
| `archive_timezone` | `"<zone>"`: one IANA zone name the operator picks for every machine, such as `"Europe/Berlin"` | Yes | Folder names are made in this zone (`build.archive_folder_name`). The root's marker records the zone and every writer refuses a marker that names another (`archive.root_problem`), so set this BEFORE the `--init` below. The default is `"UTC"`; leaving it there on one machine gives that machine's folders different names from the others'. |
| `keep_objects` | `true` | Yes | It is the default, but write it explicitly. While the share is not mounted, the capture hook finds no marker; with `keep_objects = true` it logs the refusal and the session stays in the local vault (`capture._archive_source`, the `ArchiveRootRefused` branch). With `false` that same refusal is raised and the capture fails. Never copy `keep_objects = false` from another machine. |

Leave every other key unset, so it takes its default (`docs/reference-config.toml` lists
them): `root` (`$HOME/cc-warehouse-data`, on the local disk), `keep_projections`
(`true`; never copy `false` from another machine), `archive_subagents`,
`archive_tool_results`, `archive_file_history`, `archive_history_prompts` and
`archive_project_memory` (all `true`).

**A machine with more than one Claude configuration folder** (a second Claude home, set
with `CLAUDE_CONFIG_DIR`) adds a fourth key, listing every one except the default:

```toml
extra_sources = ["<other-claude-home>/projects"]
```

and the sweep unit then runs ONE plain `ccw sweep`, never one `ccw sweep --source ...` per
folder. A plain sweep walks the default folder and each extra source, then runs ONE build
(`cli._run_sweep`, "One sweep per projects folder, then ONE build"); a `--source` run walks
only its folder and builds on its own, so several of them pay for the build's check of
every archive folder once each, which is most of a night's cost on a share. The
operator's setup owns the list of folders.

**Mark the root once**, while the share is mounted and after the config file is written.
`--init` freezes the zone into the marker, and changing it later makes every writer
refuse the whole tree, so first read the zone back from the config and confirm it is the
operator's zone, not the default `UTC`:

```
grep -n '^archive_timezone' ~/.config/cc-warehouse/config.toml
```

If that prints nothing, or a zone other than the operator's, stop and fix the config
first. Then name the zone on the command line too, so the marker cannot silently take
the default:

```
ccw archive --to <mount-point> --init --zone <zone>
```

Afterwards `<mount-point>/_archive-root.json` must show `"archive_timezone": "<zone>"`.
It writes only `_archive-root.json` (`archive.init_root`). Never run it against the
empty mount point while the share is NOT mounted: that would mark the local folder, and
the guard that keeps an unmounted share from becoming a second archive would no longer
hold. On a machine set up as described, the unmounted mount point is read-only to the
sweep's user, so `--init` fails there, with a Python `PermissionError` traceback and
exit 1 rather than a one-line refusal; if it fails, check whether the share is mounted
before anything else, and tell the human.

**What the sweep unit should run, until a code change lands.** A session that ends while
the share is away is stored in the local vault and cataloged, but its archive folder is
not written (`capture._archive_source`). A later `ccw sweep` finds that payload hash
already cataloged and skips it (`sweep.sweep`'s pre-filter, `digest in already_known`).
The sweep then runs its own build, which writes every catalog head whose folder is not
current, only when that sweep stored something new or did one of the actions in
`sweep.SIDECAR_ARCHIVED_ACTIONS` (sidecars, prompts, pastes, stranded files, a head
repair) (`cli._run_sweep`, the `if not lost and (stored or archived_sidecars)` line). On
most nights one of those happens and the sessions are filed; on a night with nothing new
they are not, and that build never writes hidden sessions. So do not rely on the sweep
alone.

There is a second reason to file those sessions BEFORE the sweep, not only after it.
During the sweep, a sub-agent whose parent session has no archive folder yet is written
to `_orphaned-subagents/<label>/` at the archive root instead of beside its parent
(`archive.write_subagent`). That copy is never moved or removed. A later sweep, run after
the parent is filed, writes a second copy beside the parent, so the tree then holds that
transcript twice. Filing owed sessions BEFORE the sweep avoids both. So, until the release after 0.1.4
(where the sweep files owed sessions first, plan `ccw-share-sweep-side`), the sweep unit
runs, within the mounted window, in this order:

```
ccw archive --to <mount-point>
ccw sweep
ccw archive --to <mount-point>
ccw archive --to <mount-point> --verify
```

`ccw archive --to` is incremental: it writes every cataloged session, hidden ones included, whose folder
is missing or out of date, reading the payload from the local vault, and skips the rest
(`archive.migrate`, called from `cli._archive_body`). The last line checks the result;
read `docs/archive-verify.md` for what that check does and does not prove.

**Never run `ccw reindex` on such a machine.** It has no marker check, and with no `--to`
it rebuilds the LIVE local catalog from whatever the archive root holds
(`cli._run_reindex`: the target defaults to `root`). Between sweeps the mount point is
empty and reindex refuses without replacing anything (`reindex.rebuild` replaces the
catalog only when it found at least one session). While the share is mounted it would
replace the catalog with one built from this machine's folder alone, so every session
still only in the local vault would lose the catalog row the next `ccw archive --to`
files it from.

Everything that writes to or reads the archive belongs inside the mounted window:

- `ccw archive --to` does not pause and wait when the share drops mid-run, as the sweep
  does; its items fail instead. Its whole run must fit inside the window.
- A scheduled `ccw repair` refuses to run whenever the share is not mounted
  (`archive.require_root`), so schedule it inside the window too, if at all.
- `--verify` reads and hashes every recorded file over the share. On a large tree it is
  slow; allow for it in the window, or run it less often than the sweep.

Neither `ccw status` nor `ccw doctor`'s `Uncaptured:` figure shows sessions that are in
the vault but not yet in the archive: that figure compares the source folder with the
catalog, not with the archive (`status.uncaptured_gap`). The signs of such sessions are
the refusal lines in `<root>/logs/capture.jsonl` and `ccw doctor`'s `desync` line.

**Shipped in 0.1.5 (use 0.1.6 or later on a machine that shares an archive):**

- The root's marker is checked each time a folder is made (`archive.make_folder`), not
  once per run, so a share that drops mid-sweep stops the writes at once.
- After each sweep that kept its archive root, a heartbeat is written:
  `heartbeat.json` in `root` (the copy `ccw doctor` reads) and `_heartbeat.json` in
  `archive_root`. It names the machine and the time, and carries an `unfiled` count of
  catalog heads with no current archive folder. That is the comparison `--verify` does
  not make (see `docs/archive-verify.md`). Read `unfiled` after a sweep: 0 means every
  session the catalog knows is filed.
- `ccw doctor` reads a share mounted only for its sweep as "share away": an ok
  `archive root` line, with `desync` and `unreadable` not checked, while the heartbeat
  shows a share write within `share_away_days` (default 3). After that it FAILs, which
  means the sweep has not reached the share for that long. Never "fix" a share-away line
  with `--init`; check the sweep's log and the mount instead (`docs/operations.md`,
  "share away").

On 0.1.4 none of these exist, and `ccw doctor` fails its `archive root` and `desync`
lines between sweeps on such a machine. Upgrade rather than work around it.

## Step 3: a plugin update that needs a human on the accept

If `ccw doctor` or the installer flagged the plugin as installed but many commits behind
this project's GitHub `master`, that update is your job specifically, not the installer's
- because updating an *existing* install is different from a fresh one:

```
claude plugin update cc-capture@cc-warehouse
```

**Do not add `-y` / `--yes` here unless you are certain you want to.** That flag accepts
whatever install command the marketplace declares *at update time*, not just "yes to this
update" - it's a supply-chain-relevant confirmation, not a convenience skip. This is
exactly why this step isn't the installer's to automate. Run it without `-y` and read what
it shows before confirming, or ASK FIRST if you can't read the prompt output directly.

Also: **the update needs a restart to take effect.** If you check `ccw doctor` again
immediately in this same session, it may still report the pre-update state. Tell the human
a restart is needed to confirm the update took, rather than declaring it done.

### Verify the update by what EXECUTES, not by what you pushed

The plugin runs from a **cached copy**, not from a checkout: `installed_plugins.json`
puts it under `~/.claude/plugins/cache/cc-warehouse/cc-capture/<gitsha>`, built from a
clone of this project's GitHub remote. Pushing to the repo changes nothing about what
runs, and neither does reinstalling `ccw` - this is the frozen-install trap one layer
over. Never report "hooks updated" on the strength of a commit or a push.

This reads the registry and digests the bytes that will actually execute. Stdlib only,
read-only, works the same on macOS and Linux:

```
python3 - <<'EOF'
import hashlib, json, pathlib, sys
REG = pathlib.Path.home() / ".claude" / "plugins" / "installed_plugins.json"
KEY = "cc-capture@cc-warehouse"
try:
    entries = json.loads(REG.read_text(encoding="utf-8"))["plugins"][KEY]
except (OSError, ValueError, KeyError):
    print(f"{KEY}: NOT INSTALLED (no entry in {REG})")
    sys.exit(1)
for entry in entries:
    root = pathlib.Path(entry["installPath"])
    hooks = root / "hooks"
    files = sorted(p for p in hooks.glob("*") if p.is_file()) if hooks.is_dir() else []
    digest = hashlib.sha256()
    for f in files:
        digest.update(f.name.encode("utf-8"))
        digest.update(f.read_bytes())
    print(f"scope        {entry.get('scope', '?')}")
    print(f"installPath  {root}")
    print(f"recorded sha {entry.get('gitCommitSha', '(none recorded)')}")
    print(f"exists       {root.is_dir()}")
    print(f"live hooks   {len(files)} file(s), bytes digest {digest.hexdigest()[:16]}")
EOF
```

**Two numbers, and you need both.** `recorded sha` is what the marketplace says it
installed. `bytes digest` is what is on disk and will run. A moved `recorded sha` with an
unmoved digest means the update did not actually land. To prove a specific change
arrived, digest the same files in your checkout and compare: they should match exactly.

Tested three ways on 2026-09-07 before being written down here: against the real registry
(reports the live path and sha), against a sandbox copy where appending one comment moved
the digest, and against an empty HOME where it exits 1 saying NOT INSTALLED. Never run
the mutation test against the live cache; use a copy.

## Step 4: scheduled catch-up jobs (optional, ASK FIRST)

The live SessionEnd hook is enough on its own for capture to work - this is proven: one
of this project's own machines runs with no scheduled jobs at all and captures fine.
Scheduled jobs only add a safety net (catching a session the live hook somehow missed)
and, if `archive_root` is set, keep that second copy current without manual runs.

This project has only written and tested the **macOS (`launchd`)** version of this
automation - see `docs/operations.md` for the exact jobs, schedules, and commands.
There is currently **no tested Linux/systemd or cron equivalent in this project.** If
you're setting this up on Linux or WSL and the operator wants the same safety net, ASK
FIRST whether they want you to improvise a `systemd --user` timer or cron entry
translating `docs/operations.md`'s schedule - don't invent one silently, since it hasn't
been tested here.

## Reporting back

Close with a plain summary covering, at minimum:
- Whether the installer's own steps (ccw present and current, plugin installed) had
  actually completed correctly, or whether you found and flagged a gap there instead.
- Whether a config file existed, what (if anything) you added, and what you asked the
  operator versus decided yourself.
- Anything you found but deliberately did not touch, and why (usually: it needs a human
  decision, or it's outside this document's scope).
